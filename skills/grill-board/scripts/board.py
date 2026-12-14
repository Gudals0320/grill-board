#!/usr/bin/env python3
"""grill-board: 2D Interrogation Board & Living Milestone SSOT CLI gatekeeper.

Manages board.json atomically, enforces Frozen Spec lock protection, maintains
turn snapshots in .board_history/, and projects SPEC.md and MILESTONE.md.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

VALID_ZONES = {"spec", "milestone", "grill", "killed"}
VALID_KINDS = {
    "invariant",
    "target",
    "deliverable",
    "context",
    "h2",
    "h3",
    "grill_pin",
    "proposal",
    "killed",
}
VALID_EPISTEMIC = {"locked", "assumption", "grill", "to_be_tested"}
VALID_EXEC_STATUS = {None, "pending", "active", "passed", "failed", "blocked", "archived"}
VALID_LINK_KINDS = {"depends_on", "verifies", "impacts", "feeds"}
VALID_DOMAINS = {"research", "product", "hybrid"}
VALID_PHASES = {"grilling", "executing", "revising_spec"}
FROZEN_PHASES = {"executing", "revising_spec"}

SEALED_FIELDS = ("zone", "kind", "title", "summary", "gate", "body")
H2_SPINE_FIELDS = ("zone", "kind", "title", "gate")
# Extra (non-schema) node keys that survive normalization
EXTRA_NODE_KEYS = ("killed_reason", "killed_at_rev", "original_zone", "resolution_note")
SCALAR_TYPES = (str, int, float, bool, type(None))

# Windows: os.replace fails with WinError 5/32 while another process (serve.py) has the target open.
WRITE_RETRY_SECONDS = 3.0
READ_RETRY_SECONDS = 0.5
_RETRYABLE_WINERRORS = {5, 32}


class BoardError(Exception):
    """CLI error. exit_code 1 = input/runtime error, 2 = seal/lock/gate/phase violation."""

    def __init__(self, code: str, message: str, exit_code: int = 1, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.details = details


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z가-힣._-]+", "-", text.strip()).strip("-")
    return (cleaned[:40] or "step").lower()


def _is_retryable_os_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _RETRYABLE_WINERRORS


def replace_with_retry(src: Path, dst: Path, retry_seconds: float | None = None) -> None:
    """os.replace with backoff on transient Windows sharing violations (WinError 5/32)."""
    budget = WRITE_RETRY_SECONDS if retry_seconds is None else retry_seconds
    deadline = time.monotonic() + budget
    delay = 0.01
    while True:
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_retryable_os_error(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp_path.write_bytes(content)
        replace_with_retry(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, content: str) -> None:
    atomic_write_bytes(path, content.encode("utf-8"))


def json_text(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json_text(data))


def read_bytes_retry(path: Path) -> bytes:
    """Read a file, retrying briefly while a concurrent os.replace holds it (Windows)."""
    deadline = time.monotonic() + READ_RETRY_SECONDS
    delay = 0.01
    while True:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise
        except OSError as exc:
            if not _is_retryable_os_error(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)


def read_json_input(path_or_dash: str) -> Any:
    try:
        if path_or_dash == "-":
            raw_bytes = sys.stdin.buffer.read()
        else:
            raw_bytes = Path(path_or_dash).read_bytes()
    except OSError as exc:
        raise BoardError("INPUT_READ_FAILED", f"입력 파일을 읽을 수 없습니다: {exc}", exit_code=1) from exc
    try:
        return json.loads(raw_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BoardError("INVALID_JSON_INPUT", f"입력 JSON 파싱 실패: {exc}", exit_code=1) from exc


def board_paths(board_dir: Path) -> dict[str, Path]:
    return {
        "dir": board_dir,
        "board": board_dir / "board.json",
        "history": board_dir / ".board_history",
        "seal": board_dir / ".board_history" / "locked_seal.json",
        "spec_md": board_dir / "SPEC.md",
        "milestone_md": board_dir / "MILESTONE.md",
        "specs_dir": board_dir / "specs",
    }


def load_board(board_dir: Path) -> dict[str, Any]:
    p = board_paths(board_dir)["board"]
    if not p.exists():
        raise BoardError("BOARD_NOT_FOUND", f"board.json 파일이 없습니다: {p}", exit_code=1)
    try:
        board = json.loads(read_bytes_retry(p).decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BoardError("CORRUPT_BOARD_JSON", f"board.json 파싱 오류: {exc}", exit_code=1) from exc
    if not isinstance(board, dict) or not isinstance(board.get("nodes", []), list):
        raise BoardError("CORRUPT_BOARD_JSON", "board.json 최상위 구조가 올바르지 않습니다 (객체 + nodes 배열).", exit_code=1)
    if not all(isinstance(n, dict) and isinstance(n.get("id"), str) for n in board.get("nodes", [])):
        raise BoardError("CORRUPT_BOARD_JSON", "board.json의 nodes 항목은 모두 id를 가진 객체여야 합니다.", exit_code=1)
    return board


def spec_archive_path(paths: dict[str, Path], version: str) -> Path:
    safe_ver = re.sub(r"[^0-9A-Za-z._-]+", "_", version)
    return paths["specs_dir"] / f"SPEC_{safe_ver}.md"


def ensure_version_unused(board: dict[str, Any], paths: dict[str, Path], version: str) -> None:
    """Spec versions are immutable: never reuse a version or overwrite its archive."""
    if not version or not version.strip():
        raise BoardError("INVALID_VERSION", "Spec 버전 문자열이 비어 있습니다.", exit_code=1)
    used = {str(h.get("version")) for h in (board.get("spec_history") or []) if isinstance(h, dict)}
    archive = spec_archive_path(paths, version)
    if version in used or archive.exists():
        raise BoardError(
            "SPEC_VERSION_EXISTS",
            (
                f"Spec 버전 '{version}'은 이미 동결·기록된 버전입니다(spec_history 또는 {archive.name}). "
                "동결된 버전 아카이브는 덮어쓸 수 없으니 새 버전 번호를 쓰세요."
            ),
            exit_code=2,
            details={"version": version, "archive": str(archive), "in_history": version in used},
        )


def _sha256_json(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def seal_fields_for(node: dict[str, Any], mode: str) -> dict[str, Any]:
    """Fields covered by a seal entry. mode 'h2_spine' (active/future H2) or 'full'."""
    if mode == "h2_spine":
        return {k: node.get(k) for k in H2_SPINE_FIELDS}
    snap = {k: node.get(k) for k in SEALED_FIELDS}
    if node.get("evidence") is not None:
        snap["evidence"] = node.get("evidence")
    return snap


def canonical_node_seal(node: dict[str, Any]) -> dict[str, Any]:
    snap = seal_fields_for(node, "full")
    return {
        "id": node["id"],
        "hash": _sha256_json(snap),
        "fields": snap,
    }


PROPOSAL_HASH_KEYS = ("id", "from_version", "to_version", "reason", "evidence_ref", "impacted_nodes", "changes")


def compute_proposal_hash(proposal: dict[str, Any]) -> str:
    """SHA-256 over the canonical content signoff-spec applies (see cmd_propose_spec)."""
    canon = {k: proposal.get(k) for k in PROPOSAL_HASH_KEYS}
    raw = json.dumps(canon, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_seal_required(board: dict[str, Any]) -> bool:
    """Once a board has been frozen, a seal file must exist (a missing seal is tamper, not 'no seal')."""
    return board.get("phase", "grilling") != "grilling" or bool(board.get("spec_history"))


def must_be_sealed(node: dict[str, Any], phase: str) -> bool:
    if node.get("zone") == "killed":
        return False
    if node.get("exec_status") == "archived":
        return True
    if phase in FROZEN_PHASES:
        if node.get("zone") == "spec":
            return True
        if node.get("zone") == "milestone" and node.get("kind") == "h2":
            return True
    return False


def build_locked_seal(board: dict[str, Any]) -> dict[str, Any]:
    sealed_nodes: dict[str, Any] = {}
    phase = board.get("phase", "grilling")
    for node in board.get("nodes", []):
        if not must_be_sealed(node, phase):
            continue
        if node.get("zone") == "milestone" and node.get("kind") == "h2" and node.get("exec_status") != "archived":
            # For active/future H2s, body (future memo) may evolve, while title/gate/zone/kind stay sealed!
            h2_fields = seal_fields_for(node, "h2_spine")
            sealed_nodes[node["id"]] = {
                "id": node["id"],
                "mode": "h2_spine",
                "hash": _sha256_json(h2_fields),
                "fields": h2_fields,
            }
        else:
            entry = canonical_node_seal(node)
            entry["mode"] = "full"
            sealed_nodes[node["id"]] = entry
    seal: dict[str, Any] = {
        "spec_version": board.get("spec_version"),
        "revision": board.get("revision"),
        "sealed_at": now_iso(),
        "nodes": sealed_nodes,
    }
    proposal = board.get("active_proposal")
    if isinstance(proposal, dict) and proposal.get("content_sha256"):
        seal["active_proposal_sha256"] = proposal["content_sha256"]
    return seal


def read_seal(board_dir: Path) -> dict[str, Any] | None:
    """Return the parsed seal, None if the file is missing. Raises OSError/ValueError if unreadable/corrupt."""
    seal_path = board_paths(board_dir)["seal"]
    try:
        raw = read_bytes_retry(seal_path)
    except FileNotFoundError:
        return None
    seal = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(seal, dict) or not isinstance(seal.get("nodes") or {}, dict):
        raise ValueError("locked_seal.json 구조가 올바르지 않습니다.")
    return seal


def sealed_node_map(board_dir: Path) -> dict[str, Any]:
    """Seal entries by node id ({} if no seal). Commands call this only after check_tamper passed."""
    try:
        seal = read_seal(board_dir)
    except (OSError, ValueError) as exc:
        raise BoardError("SEAL_UNREADABLE", f"봉인 파일(locked_seal.json)을 읽을 수 없습니다: {exc}", exit_code=2) from exc
    return (seal or {}).get("nodes") or {}


def check_tamper(board_dir: Path, board: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare board.json against locked_seal.json. Each violation: {id, code, issue, ...}."""
    try:
        seal = read_seal(board_dir)
    except ValueError:  # includes JSONDecodeError / UnicodeDecodeError
        return [{"id": "__seal__", "code": "SEAL_CORRUPT", "issue": "locked_seal.json 파일이 손상되었습니다."}]
    except OSError as exc:
        return [{"id": "__seal__", "code": "SEAL_UNREADABLE", "issue": f"locked_seal.json 파일을 읽을 수 없습니다: {exc}"}]
    if seal is None:
        if is_seal_required(board):
            return [{
                "id": "__seal__",
                "code": "SEAL_MISSING",
                "issue": "동결 이후의 보드인데 봉인 파일(locked_seal.json)이 없습니다. 봉인을 복구하기 전에는 Spec을 신뢰할 수 없습니다.",
            }]
        return []

    sealed_map: dict[str, Any] = seal.get("nodes") or {}
    phase = board.get("phase", "grilling")
    current_map = {n["id"]: n for n in board.get("nodes", []) if isinstance(n, dict) and "id" in n}
    violations: list[dict[str, Any]] = []
    for nid, expected in sealed_map.items():
        exp_fields = expected.get("fields") if isinstance(expected, dict) else None
        if not isinstance(exp_fields, dict) or _sha256_json(exp_fields) != expected.get("hash"):
            violations.append({
                "id": nid,
                "code": "SEAL_HASH_MISMATCH",
                "issue": "봉인 파일의 SHA-256 해시와 봉인 필드 기록이 맞지 않습니다(봉인 파일 변조 의심).",
            })
            continue
        mode = expected.get("mode") or "full"
        cur = current_map.get(nid)
        if cur is None:
            violations.append({
                "id": nid,
                "code": "LOCKED_NODE_DELETED",
                "issue": "동결(Locked) 노드가 삭제되었습니다.",
                "before": exp_fields,
                "after": None,
            })
            continue
        if cur.get("zone") == "killed":
            violations.append({
                "id": nid,
                "code": "LOCKED_NODE_KILLED",
                "issue": "동결(Locked) 노드가 승인 없이 Killed로 이동되었습니다.",
                "before": exp_fields,
                "after": {"zone": "killed"},
            })
            continue
        cur_fields = seal_fields_for(cur, "h2_spine" if mode == "h2_spine" else "full")
        changed_fields: dict[str, dict[str, Any]] = {}
        for f in sorted(set(exp_fields) | set(cur_fields)):
            before_val = exp_fields.get(f)
            after_val = cur_fields.get(f)
            if before_val != after_val:
                changed_fields[f] = {"before": before_val, "after": after_val}
        if changed_fields or _sha256_json(cur_fields) != expected.get("hash"):
            violations.append({
                "id": nid,
                "code": "LOCKED_NODE_MUTATED",
                "issue": "동결(Locked) 노드가 승인 절차(signoff-spec) 없이 변조되었습니다.",
                "changed_fields": changed_fields,
            })

    if phase in FROZEN_PHASES:
        for nid, node in current_map.items():
            if nid in sealed_map or node.get("zone") == "killed":
                continue
            if node.get("zone") == "spec" or (node.get("zone") == "milestone" and node.get("kind") == "h2"):
                violations.append({
                    "id": nid,
                    "code": "UNSEALED_NODE",
                    "issue": "동결 이후 봉인 없이 추가된 Spec/H2 노드입니다 (`propose-spec` → `signoff-spec`으로만 추가할 수 있습니다).",
                })

    proposal = board.get("active_proposal")
    sealed_prop_hash = seal.get("active_proposal_sha256")
    if proposal:
        stored = proposal.get("content_sha256") if isinstance(proposal, dict) else None
        legacy = stored is None and sealed_prop_hash is None
        if not legacy:
            actual = compute_proposal_hash(proposal) if isinstance(proposal, dict) else None
            if stored != actual or sealed_prop_hash != actual:
                violations.append({
                    "id": (proposal.get("id") if isinstance(proposal, dict) else None) or "__proposal__",
                    "code": "PROPOSAL_TAMPERED",
                    "issue": "Spec 변경 제안서(active_proposal)가 propose-spec 이후 변경되었습니다. `reject-spec` 후 다시 제안하세요.",
                })
    elif sealed_prop_hash:
        violations.append({
            "id": "__proposal__",
            "code": "PROPOSAL_TAMPERED",
            "issue": "봉인된 Spec 변경 제안서가 signoff-spec/reject-spec 없이 사라졌습니다.",
        })
    return violations


def normalize_and_validate_node(raw: dict[str, Any], index_fallback: int = 0) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise BoardError("INVALID_NODE", "노드 데이터는 JSON 객체여야 합니다.")
    nid = str(raw.get("id", "")).strip()
    if not nid or not re.match(r"^[A-Za-z0-9_.-]{1,32}$", nid):
        raise BoardError("INVALID_NODE_ID", f"유효하지 않은 노드 ID입니다: {nid!r} (영문/숫자/점/하이픈 1~32자)")

    zone = raw.get("zone")
    if zone not in VALID_ZONES:
        raise BoardError("INVALID_ZONE", f"노드 {nid}: 유효하지 않은 zone={zone!r} ({sorted(VALID_ZONES)})")

    default_kind = {
        "spec": "invariant",
        "milestone": "h2",
        "grill": "grill_pin",
        "killed": "killed",
    }[zone]
    kind = raw.get("kind") or default_kind
    if kind not in VALID_KINDS:
        raise BoardError("INVALID_KIND", f"노드 {nid}: 유효하지 않은 kind={kind!r}")

    default_epistemic = "grill" if zone == "grill" else "assumption"
    epistemic = raw.get("epistemic") or default_epistemic
    if epistemic not in VALID_EPISTEMIC:
        raise BoardError(
            "INVALID_EPISTEMIC",
            f"노드 {nid}: 유효하지 않은 epistemic={epistemic!r} ({sorted(VALID_EPISTEMIC)})",
        )

    exec_status = raw.get("exec_status")
    if zone == "milestone" and exec_status is None:
        exec_status = "pending"
    if exec_status not in VALID_EXEC_STATUS:
        raise BoardError("INVALID_EXEC_STATUS", f"노드 {nid}: 유효하지 않은 exec_status={exec_status!r}")

    title = str(raw.get("title", "")).strip()
    if not title:
        raise BoardError("MISSING_TITLE", f"노드 {nid}: title이 비어 있습니다.")

    links_raw = raw.get("links") or []
    if not isinstance(links_raw, list):
        raise BoardError("INVALID_NODE", f"노드 {nid}: links는 배열이어야 합니다.")
    links: list[dict[str, str]] = []
    for item in links_raw:
        if isinstance(item, str):
            links.append({"to": item.strip(), "kind": "depends_on"})
        elif isinstance(item, dict) and item.get("to"):
            lkind = item.get("kind", "depends_on")
            if lkind not in VALID_LINK_KINDS:
                raise BoardError("INVALID_LINK_KIND", f"노드 {nid}: 유효하지 않은 link kind={lkind!r}")
            links.append({"to": str(item["to"]).strip(), "kind": lkind})

    options_raw = raw.get("options") or []
    if not isinstance(options_raw, list):
        raise BoardError("INVALID_NODE", f"노드 {nid}: options는 배열이어야 합니다.")
    options: list[dict[str, Any]] = []
    for opt in options_raw:
        if not isinstance(opt, dict) or not opt.get("key") or not opt.get("label"):
            raise BoardError("INVALID_OPTION", f"노드 {nid}: options 항목에는 key와 label이 필요합니다.")
        options.append({
            "key": str(opt["key"]).strip(),
            "label": str(opt["label"]).strip(),
            "effect": str(opt.get("effect", "")).strip(),
            "impacts": [str(x).strip() for x in (opt.get("impacts") or []) if str(x).strip()],
        })

    def clean_opt_str(val: Any) -> str | None:
        if val is None:
            return None
        s = str(val).strip()
        return s or None

    thread_raw = raw.get("thread") or []
    if isinstance(thread_raw, str):
        thread_list = [p.strip() for p in re.split(r"\n\s*\n", thread_raw) if p.strip()]
    elif isinstance(thread_raw, list):
        thread_list = [str(p).strip() for p in thread_raw if str(p).strip()]
    else:
        thread_list = []

    node: dict[str, Any] = {
        "id": nid,
        "zone": zone,
        "kind": kind,
        "epistemic": epistemic,
        "exec_status": exec_status,
        "group": clean_opt_str(raw.get("group")),
        "parent": clean_opt_str(raw.get("parent")),
        "anchor": clean_opt_str(raw.get("anchor")),
        "order": parse_order(raw.get("order"), nid, index_fallback),
        "title": title,
        "summary": str(raw.get("summary") or "").strip(),
        "thread": thread_list,
        "recommendation": clean_opt_str(raw.get("recommendation")),
        "ask": clean_opt_str(raw.get("ask")),
        "gate": clean_opt_str(raw.get("gate")),
        "branch_on_fail": clean_opt_str(raw.get("branch_on_fail")),
        "options": options,
        "evidence": normalize_evidence(raw.get("evidence"), nid),
        "links": links,
        "body": str(raw.get("body") or "").strip(),
    }
    for extra_key in EXTRA_NODE_KEYS:
        if raw.get(extra_key) is not None:
            node[extra_key] = raw[extra_key]
    return node


def parse_order(value: Any, nid: str, index_fallback: int) -> int:
    if value is None:
        return (int(index_fallback) + 1) * 10
    if isinstance(value, bool):
        raise BoardError("INVALID_ORDER", f"노드 {nid}: order는 숫자여야 합니다: {value!r}")
    if isinstance(value, int):
        return value
    try:
        num = float(value) if isinstance(value, (float, str)) else float("nan")
    except ValueError:
        num = float("nan")
    if num != num or num in (float("inf"), float("-inf")):
        raise BoardError("INVALID_ORDER", f"노드 {nid}: order는 숫자여야 합니다: {value!r}")
    return int(num)


def normalize_evidence(raw: Any, nid: str) -> dict[str, Any] | None:
    """evidence = {summary: str, metrics: {key: scalar}, artifacts: [str], ...extra keys kept}."""
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        return {"summary": text, "metrics": {}, "artifacts": []} if text else None
    if not isinstance(raw, dict):
        raise BoardError(
            "INVALID_EVIDENCE",
            f"노드 {nid}: evidence는 {{summary: 문자열, metrics: 객체, artifacts: 문자열 배열}} 형식이어야 합니다.",
        )
    ev = dict(raw)
    summary = raw.get("summary")
    if summary is None:
        summary = ""
    elif not isinstance(summary, str):
        if isinstance(summary, (int, float, bool)):
            summary = str(summary)
        else:
            raise BoardError("INVALID_EVIDENCE", f"노드 {nid}: evidence.summary는 문자열이어야 합니다.")
    metrics = raw.get("metrics")
    if metrics is None:
        metrics = {}
    if not isinstance(metrics, dict) or not all(isinstance(v, SCALAR_TYPES) for v in metrics.values()):
        raise BoardError("INVALID_EVIDENCE", f"노드 {nid}: evidence.metrics는 {{이름: 숫자/문자열}} 객체여야 합니다.")
    artifacts = raw.get("artifacts")
    if artifacts is None:
        artifacts = []
    elif isinstance(artifacts, str):
        artifacts = [artifacts] if artifacts.strip() else []
    elif isinstance(artifacts, list) and all(isinstance(a, (str, int, float)) and not isinstance(a, bool) for a in artifacts):
        artifacts = [a if isinstance(a, str) else str(a) for a in artifacts]
    else:
        raise BoardError("INVALID_EVIDENCE", f"노드 {nid}: evidence.artifacts는 문자열 배열이어야 합니다.")
    ev["summary"] = summary
    ev["metrics"] = metrics
    ev["artifacts"] = artifacts
    return ev


def sort_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    zone_rank = {"spec": 0, "milestone": 1, "grill": 2, "killed": 3}
    kind_rank = {"h2": 0, "h3": 1}
    return sorted(
        nodes,
        key=lambda n: (
            zone_rank.get(n.get("zone", "spec"), 9),
            kind_rank.get(n.get("kind", ""), 5),
            n.get("parent") or "",
            int(n.get("order", 0)),
            n.get("id", ""),
        ),
    )


def validate_board_structure(board: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    nodes = board.get("nodes", [])
    ids: set[str] = set()
    for n in nodes:
        nid = n["id"]
        if nid in ids:
            raise BoardError("DUPLICATE_NODE_ID", f"중복된 노드 ID가 있습니다: {nid}")
        ids.add(nid)

    for n in nodes:
        if n.get("parent") and n["parent"] not in ids:
            warnings.append(f"노드 {n['id']}: parent={n['parent']!r} 노드가 보드에 없습니다.")
        if n.get("anchor") and n["anchor"] not in ids:
            warnings.append(f"노드 {n['id']}: anchor={n['anchor']!r} 노드가 보드에 없습니다.")
        for link in n.get("links", []):
            if link["to"] not in ids:
                warnings.append(f"노드 {n['id']}: link 대상 {link['to']!r} 노드가 보드에 없습니다.")

    # Check DAG cycle in milestone depends_on links
    adj: dict[str, list[str]] = {n["id"]: [] for n in nodes if n.get("zone") == "milestone"}
    for n in nodes:
        if n.get("zone") != "milestone":
            continue
        for link in n.get("links", []):
            if link.get("kind") == "depends_on" and link["to"] in adj:
                adj[n["id"]].append(link["to"])

    visited: dict[str, int] = {}

    def dfs(u: str) -> bool:
        visited[u] = 1
        for v in adj.get(u, []):
            state = visited.get(v, 0)
            if state == 1:
                return True
            if state == 0 and dfs(v):
                return True
        visited[u] = 2
        return False

    for u in adj:
        if visited.get(u, 0) == 0 and dfs(u):
            raise BoardError("MILESTONE_DAG_CYCLE", f"Milestone 의존성(depends_on)에 순환(Cycle)이 있습니다 (시작 노드: {u}).")

    active_grills = [
        n for n in nodes if n.get("zone") != "killed" and (n.get("zone") == "grill" or n.get("epistemic") == "grill")
    ]
    if len(active_grills) > 5:
        warnings.append(
            f"활성 Grill Pin이 {len(active_grills)}개입니다. 사용자의 인지 부하를 막기 위해 한 라운드당 3~5개 이하로 압축하세요."
        )

    active_h3 = [
        n
        for n in nodes
        if n.get("zone") == "milestone"
        and n.get("kind") == "h3"
        and n.get("exec_status") in {"pending", "active"}
    ]
    if len(active_h3) > 5:
        warnings.append(
            f"활성/대기 H3가 {len(active_h3)}개입니다. Rolling Wave 원칙에 따라 당장 앞선 1~3스텝만 구체화하고 미래 단계는 H2 메모로 남기는 것을 권장합니다."
        )
    return warnings


def evaluate_freeze_readiness(board: dict[str, Any]) -> dict[str, Any]:
    nodes = [n for n in board.get("nodes", []) if n.get("zone") != "killed"]
    spec_nodes = [n for n in nodes if n.get("zone") == "spec"]
    h2_nodes = [n for n in nodes if n.get("zone") == "milestone" and n.get("kind") == "h2"]
    h3_nodes = [n for n in nodes if n.get("zone") == "milestone" and n.get("kind") == "h3"]

    open_grills = [n["id"] for n in nodes if n.get("zone") == "grill" or n.get("epistemic") == "grill"]
    open_assumptions = [n["id"] for n in nodes if n.get("epistemic") == "assumption"]
    h2_missing_gates = [n["id"] for n in h2_nodes if not (n.get("gate") or "").strip()]

    # Every spec node marked to_be_tested must be targeted by a milestone (H2/H3) verifies link
    verified_targets: set[str] = set()
    for m in h2_nodes + h3_nodes:
        for link in m.get("links", []):
            if link.get("kind") == "verifies":
                verified_targets.add(link["to"])

    unlinked_tbt = [
        n["id"]
        for n in spec_nodes
        if n.get("epistemic") == "to_be_tested" and n["id"] not in verified_targets
    ]

    blockers: list[str] = []
    if not spec_nodes:
        blockers.append("Spec 구역에 최소 1개 이상의 노드가 필요합니다.")
    if not h2_nodes:
        blockers.append("Milestone 구역에 최소 1개 이상의 H2 척추 노드가 필요합니다.")
    if open_grills:
        blockers.append(f"해소되지 않은 Grill Pin이 남아 있습니다: {', '.join(open_grills)}")
    if open_assumptions:
        blockers.append(
            f"정리되지 않은 AI Assumption이 남아 있습니다(Locked 확정, Killed 기각, 또는 To-Be-Tested 실험 승격 필요): {', '.join(open_assumptions)}"
        )
    if h2_missing_gates:
        blockers.append(f"검증 게이트(gate)가 비어 있는 H2 노드가 있습니다: {', '.join(h2_missing_gates)}")
    if unlinked_tbt:
        blockers.append(
            f"To-Be-Tested 상태인 Spec 가설 중 검증 마일스톤(verifies 링크)이 연결되지 않은 노드가 있습니다: {', '.join(unlinked_tbt)}"
        )
    if board.get("active_proposal"):
        blockers.append("처리되지 않은 Spec 변경 제안서(active_proposal)가 열려 있습니다.")

    return {
        "ready": len(blockers) == 0,
        "blockers": blockers,
        "open_grills": open_grills,
        "open_assumptions": open_assumptions,
        "h2_missing_gates": h2_missing_gates,
        "unlinked_to_be_tested": unlinked_tbt,
    }


def render_spec_markdown(board: dict[str, Any]) -> str:
    title = board.get("title", "Untitled Project")
    version = board.get("spec_version", "v0.1-draft")
    phase = board.get("phase", "grilling")
    rev = board.get("revision", 1)
    updated = board.get("updated_at", "")

    status_label = {
        "grilling": "DRAFT (심문 중 — 아직 동결되지 않음)",
        "executing": "FROZEN (동결됨 — AI 임의 수정 금지 / Read-only)",
        "revising_spec": "FROZEN + PROPOSAL PENDING (변경 제안 심문 중)",
    }.get(phase, phase)

    lines: list[str] = [
        f"# SPEC: {title} ({version})",
        "",
        f"- **상태**: {status_label}",
        f"- **보드 리비전**: `r{rev}` ({updated})",
        "",
    ]

    if phase == "executing":
        lines.extend([
            "> **주의 (Read-only 기준선)**: 이 문서는 `grill-board`에서 자동 생성된 동결 스펙입니다.",
            "> 구현·실험 중 막히더라도 목표 수치나 불변식을 임의로 낮추지 마세요. 반증이 나오면 `board.py propose-spec`으로 변경 제안서를 올리고 사용자의 승인을 받아야 합니다.",
            "",
        ])

    proposal = board.get("active_proposal")
    if proposal:
        lines.extend([
            f"## [승인 대기] Spec 변경 제안 ({proposal.get('from_version')} → {proposal.get('to_version')})",
            "",
            f"- **사유**: {proposal.get('reason')}",
            f"- **근거/반증 데이터**: {proposal.get('evidence_ref') or '없음'}",
            f"- **영향받는 마일스톤**: {', '.join(proposal.get('impacted_nodes') or []) or '없음'}",
            "",
        ])

    spec_nodes = [n for n in board.get("nodes", []) if n.get("zone") == "spec"]
    groups: dict[str, list[dict[str, Any]]] = {}
    kind_titles = {
        "invariant": "불변식 및 제약 조건 (Invariants & Constraints)",
        "target": "정량 목표 및 통과 게이트 (Quantitative Targets)",
        "deliverable": "최종 산출물 해부도 (Deliverables Anatomy)",
        "context": "배경 및 전제 (Context & Assumptions)",
    }
    for n in spec_nodes:
        gname = n.get("group") or kind_titles.get(n.get("kind", "invariant"), "기타 Spec")
        groups.setdefault(gname, []).append(n)

    for gname, gnodes in groups.items():
        lines.append(f"## {gname}")
        lines.append("")
        for n in gnodes:
            epi = n.get("epistemic", "locked").upper()
            lines.append(f"### [{n['id']}] {n['title']} `[{epi}]`")
            if n.get("summary"):
                lines.append(f"- **핵심 기준**: {n['summary']}")
            if n.get("gate"):
                lines.append(f"- **검증 게이트**: {n['gate']}")
            if n.get("body"):
                lines.append("")
                lines.append(n["body"])
            lines.append("")

    history = board.get("spec_history") or []
    if history:
        lines.append("## Spec 버전 이력")
        lines.append("")
        lines.append("| 버전 | 시각 | 변경/동결 사유 |")
        lines.append("|---|---|---|")
        for h in history:
            lines.append(f"| `{h.get('version')}` | {h.get('frozen_at', '')} | {h.get('reason', '')} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_milestone_markdown(board: dict[str, Any]) -> str:
    title = board.get("title", "Untitled Project")
    version = board.get("spec_version", "v0.1-draft")
    phase = board.get("phase", "grilling")
    rev = board.get("revision", 1)

    lines: list[str] = [
        f"# LIVING MILESTONE: {title}",
        "",
        f"- **기준 Spec**: `{version}` · **단계**: `{phase}` · **리비전**: `r{rev}`",
        "",
    ]

    nodes = board.get("nodes", [])
    grills = [n for n in nodes if n.get("zone") == "grill"]
    if grills:
        lines.append("## 열린 심문 말풍선 (Open Grill Pins)")
        lines.append("")
        for g in grills:
            anchor = f" (대상: `{g['anchor']}`)" if g.get("anchor") else ""
            lines.append(f"### `[{g['id']}]` {g['title']}{anchor}")
            if g.get("thread"):
                for para in g["thread"]:
                    lines.append(f"{para}")
                    lines.append("")
            elif g.get("summary"):
                lines.append(f"{g['summary']}")
                lines.append("")
            if g.get("recommendation"):
                lines.append(f"- **추천 방향**: {g['recommendation']}")
            if g.get("ask"):
                lines.append(f"- **질문**: {g['ask']}")
            for opt in g.get("options") or []:
                imp = f" → 영향: {', '.join(opt['impacts'])}" if opt.get("impacts") else ""
                lines.append(f"  - 참고 방향 {opt['key']} ({opt['label']}): {opt.get('effect', '')}{imp}")
            lines.append("")

    h2_nodes = [n for n in nodes if n.get("zone") == "milestone" and n.get("kind") == "h2"]
    h3_by_parent: dict[str, list[dict[str, Any]]] = {}
    orphan_h3: list[dict[str, Any]] = []
    h2_ids = {n["id"] for n in h2_nodes}
    for n in nodes:
        if n.get("zone") == "milestone" and n.get("kind") == "h3":
            pid = n.get("parent")
            if pid and pid in h2_ids:
                h3_by_parent.setdefault(pid, []).append(n)
            else:
                orphan_h3.append(n)

    archived_h2 = [n for n in h2_nodes if n.get("exec_status") == "archived"]
    active_or_future_h2 = [n for n in h2_nodes if n.get("exec_status") != "archived"]

    if archived_h2:
        lines.append("## 완료된 마일스톤 증거 아카이브 (Frozen Evidence)")
        lines.append("")
        for h2 in archived_h2:
            ev = h2.get("evidence") or {}
            lines.append(f"### [{h2['id']}] {h2['title']} `[ARCHIVED / LOCKED]`")
            lines.append(f"- **통과 게이트**: {h2.get('gate') or h2.get('summary') or '-'}")
            lines.append(f"- **핵심 달성 증거**: {ev.get('summary') or h2.get('summary') or '-'}")
            metrics = ev.get("metrics") or {}
            if metrics:
                m_str = ", ".join(f"`{k}={v}`" for k, v in metrics.items())
                lines.append(f"- **핵심 수치**: {m_str}")
            artifacts = ev.get("artifacts") or []
            if artifacts:
                a_str = ", ".join(f"`{a}`" for a in artifacts)
                lines.append(f"- **근거 산출물**: {a_str}")
            lines.append("")

    lines.append("## 활성 및 예정 마일스톤 (Rolling Wave)")
    lines.append("")
    for h2 in active_or_future_h2:
        st = (h2.get("exec_status") or "pending").upper()
        epi = (h2.get("epistemic") or "locked").upper()
        deps = [l["to"] for l in h2.get("links", []) if l.get("kind") == "depends_on"]
        verifies = [l["to"] for l in h2.get("links", []) if l.get("kind") == "verifies"]
        lines.append(f"## [{h2['id']}] {h2['title']} `[{st} · {epi}]`")
        if h2.get("summary"):
            lines.append(f"- **요약**: {h2['summary']}")
        if h2.get("gate"):
            lines.append(f"- **최종 검증 게이트**: {h2['gate']}")
        if deps:
            lines.append(f"- **선행 의존성**: {', '.join(f'`{d}`' for d in deps)}")
        if verifies:
            lines.append(f"- **대조 Spec**: {', '.join(f'`{v}`' for v in verifies)}")
        if h2.get("body"):
            lines.append(f"- **메모/가설**: {h2['body']}")
        lines.append("")

        children = h3_by_parent.get(h2["id"], [])
        for h3 in children:
            cst = (h3.get("exec_status") or "pending").upper()
            cepi = (h3.get("epistemic") or "locked").upper()
            lines.append(f"### [{h3['id']}] {h3['title']} `[{cst} · {cepi}]`")
            if h3.get("summary"):
                lines.append(f"- **작업**: {h3['summary']}")
            if h3.get("gate"):
                lines.append(f"- **통과 판정 기준**: {h3['gate']}")
            if h3.get("branch_on_fail"):
                lines.append(f"- **실패 시 분기**: {h3['branch_on_fail']}")
            if h3.get("body"):
                lines.append("")
                lines.append(h3["body"])
            lines.append("")

    for h3 in orphan_h3:
        lines.append(f"### [{h3['id']}] {h3['title']} `[{(h3.get('exec_status') or 'pending').upper()}]`")
        if h3.get("summary"):
            lines.append(f"- **작업**: {h3['summary']}")
        lines.append("")

    killed = [n for n in nodes if n.get("zone") == "killed"]
    if killed:
        lines.append("## 기각된 대안 및 폐기 가설 (Killed / Do Not Resurrect)")
        lines.append("")
        for k in killed:
            reason = k.get("killed_reason") or k.get("summary") or "기각됨"
            lines.append(f"- **`[{k['id']}]` {k['title']}**: {reason}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def remove_with_retry(path: Path) -> None:
    deadline = time.monotonic() + WRITE_RETRY_SECONDS
    delay = 0.01
    while True:
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if not _is_retryable_os_error(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)


def save_board_and_projections(
    board_dir: Path,
    board: dict[str, Any],
    action_type: str,
    action_summary: str,
    update_seal: bool = False,
    archive_spec_version: str | None = None,
    seal_data: dict[str, Any] | None = None,
) -> list[str]:
    """Persist board.json (+ snapshot, + seal, + spec archive) as one unit, then projections.

    Write order: spec archive (new file) -> snapshot -> seal -> board.json. If any step fails,
    every earlier step is rolled back (old seal restored) so board.json and locked_seal.json
    never disagree, and a JSON IO_ERROR (exit 1) is raised. SPEC.md / MILESTONE.md are
    regenerable projections: their failure only adds a warning.
    """
    paths = board_paths(board_dir)
    board["nodes"] = sort_nodes(board.get("nodes", []))
    warnings = validate_board_structure(board)

    board["updated_at"] = now_iso()
    board["last_action"] = {
        "type": action_type,
        "summary": action_summary,
        "at": board["updated_at"],
    }
    board_text = json_text(board)
    rev = int(board.get("revision", 1))
    snap_path = paths["history"] / f"{rev:04d}_{slugify(action_type)}.json"
    spec_md = render_spec_markdown(board)
    milestone_md = render_milestone_markdown(board)

    archive_path: Path | None = None
    if archive_spec_version:
        archive_path = spec_archive_path(paths, archive_spec_version)
        if archive_path.exists():
            raise BoardError(
                "SPEC_VERSION_EXISTS",
                f"Spec 아카이브 {archive_path.name}가 이미 있습니다. 동결된 버전 아카이브는 덮어쓸 수 없습니다.",
                exit_code=2,
            )
    if seal_data is None and update_seal:
        seal_data = build_locked_seal(board)
    seal_text = json_text(seal_data) if seal_data is not None else None

    created: list[Path] = []
    seal_written = False
    seal_backup: bytes | None = None
    try:
        paths["history"].mkdir(parents=True, exist_ok=True)
        if archive_path is not None:
            atomic_write_text(archive_path, spec_md)
            created.append(archive_path)
        snap_existed = snap_path.exists()
        atomic_write_text(snap_path, board_text)
        if not snap_existed:
            created.append(snap_path)
        if seal_text is not None:
            try:
                seal_backup = read_bytes_retry(paths["seal"])
            except FileNotFoundError:
                seal_backup = None
            atomic_write_text(paths["seal"], seal_text)
            seal_written = True
        atomic_write_text(paths["board"], board_text)
    except OSError as exc:
        rollback_errors: list[str] = []
        if seal_written:
            try:
                if seal_backup is None:
                    remove_with_retry(paths["seal"])
                else:
                    atomic_write_bytes(paths["seal"], seal_backup)
            except OSError as rb_exc:
                rollback_errors.append(f"locked_seal.json: {rb_exc}")
        for p in reversed(created):
            try:
                remove_with_retry(p)
            except OSError as rb_exc:
                rollback_errors.append(f"{p.name}: {rb_exc}")
        raise BoardError(
            "IO_ERROR",
            (
                f"보드 저장에 실패해 이번 변경을 되돌렸습니다 ({exc}). "
                "뷰어 서버 등 다른 프로세스가 파일을 잡고 있지 않은지 확인한 뒤 같은 명령을 다시 실행하세요."
            ),
            exit_code=1,
            details={"error": str(exc), "rollback_errors": rollback_errors},
        ) from exc

    for target_path, text in ((paths["spec_md"], spec_md), (paths["milestone_md"], milestone_md)):
        try:
            atomic_write_text(target_path, text)
        except OSError as exc:
            warnings.append(f"{target_path.name} 갱신 실패({exc}) — `board.py export`로 다시 생성하세요.")
    return warnings


def is_h2_node(node: dict[str, Any] | None) -> bool:
    return bool(node) and node.get("zone") == "milestone" and node.get("kind") == "h2"


def guard_frozen_structure(phase: str, before: dict[str, Any] | None, after: dict[str, Any]) -> None:
    """After freeze, Spec nodes and H2 spine nodes can only be added through propose-spec/signoff-spec."""
    if phase not in FROZEN_PHASES:
        return
    nid = after["id"]
    if after.get("zone") == "spec" and (before is None or before.get("zone") != "spec"):
        if before is None:
            raise BoardError(
                "LOCKED_SPEC_ADD_DENIED",
                f"Spec이 동결된 상태({phase})에서는 새 Spec 노드 '{nid}'를 patch로 바로 추가할 수 없습니다 (`propose-spec` 사용).",
                exit_code=2,
            )
        raise BoardError(
            "LOCKED_SPEC_ZONE",
            f"동결 이후에는 patch로 노드를 Spec 구역으로 옮길 수 없습니다 (`propose-spec` 사용): {nid}",
            exit_code=2,
        )
    if is_h2_node(after) and not is_h2_node(before):
        raise BoardError(
            "LOCKED_H2_ADD_DENIED",
            (
                f"Spec이 동결된 상태({phase})에서는 patch로 H2 척추 노드 '{nid}'를 추가하거나 H2로 바꿀 수 없습니다. "
                "새 H2는 `propose-spec` 변경안(op: add, zone: milestone, kind: h2)으로 올려 승인받으세요. "
                "하위 작업을 추가하려면 kind: \"h3\"와 parent를 명시하세요."
            ),
            exit_code=2,
        )


def guard_reserved_kind(before: dict[str, Any] | None, after: dict[str, Any]) -> None:
    if after.get("kind") == "proposal" and not (before and before.get("kind") == "proposal"):
        raise BoardError(
            "PROPOSAL_KIND_RESERVED",
            f"kind='proposal' 노드는 `propose-spec`만 만들 수 있습니다: {after['id']}",
            exit_code=2,
        )


def guard_not_active_proposal(board: dict[str, Any], nid: str, where: str) -> None:
    proposal = board.get("active_proposal")
    if isinstance(proposal, dict) and proposal.get("id") == nid:
        raise BoardError(
            "PROPOSAL_CARD_LOCKED",
            (
                f"활성 Spec 변경 제안 카드 '{nid}'는 patch({where})로 수정·해소할 수 없습니다. "
                "승인은 `signoff-spec`, 기각은 `reject-spec`, 내용 수정은 `reject-spec` 후 `propose-spec`으로 다시 올리세요."
            ),
            exit_code=2,
        )


def enforce_patch_lock_rules(
    board_dir: Path,
    board: dict[str, Any],
    existing: dict[str, Any],
    incoming: dict[str, Any],
    allow_unlock: bool = False,
    original: dict[str, Any] | None = None,
    seal_nodes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check one patch item against the lock rules and return the merged node.

    existing: current in-patch state (merge base). original: pre-patch state, used as the lock
    basis so a later item in the same patch cannot ride on an earlier item's downgrade.
    """
    nid = existing["id"]
    phase = board.get("phase", "grilling")
    basis = original if original is not None else existing
    merged = merge_node_patch(existing, incoming)

    # 1. Cryptographic seal from freeze / complete-h2 / signoff-spec: the merged result must keep sealed fields.
    if seal_nodes is None:
        seal_nodes = sealed_node_map(board_dir)
    sealed_entry = seal_nodes.get(nid)
    if sealed_entry:
        mode = sealed_entry.get("mode") or "full"
        before_fields = sealed_entry.get("fields") or {}
        after_fields = seal_fields_for(merged, "h2_spine" if mode == "h2_spine" else "full")
        for field in sorted(set(before_fields) | set(after_fields)):
            if before_fields.get(field) != after_fields.get(field):
                raise BoardError(
                    "LOCKED_MUTATION_DENIED",
                    (
                        f"동결된 노드 '{nid}'의 '{field}' 필드는 patch로 직접 수정할 수 없습니다. "
                        "실험 반증이나 요구사항 변경이 생겼다면 `board.py propose-spec`으로 Spec 변경 제안서를 올리고 "
                        "사용자의 승인(`signoff-spec`)을 받으세요."
                    ),
                    exit_code=2,
                    details={"id": nid, "field": field, "before": before_fields.get(field), "attempted": after_fields.get(field)},
                )
        if merged.get("epistemic") != basis.get("epistemic"):
            raise BoardError(
                "LOCKED_MUTATION_DENIED",
                (
                    f"동결된 노드 '{nid}'의 epistemic 상태({basis.get('epistemic')} → {merged.get('epistemic')})를 patch로 바꿀 수 없습니다. "
                    "To-Be-Tested 가설 확정은 `complete-h2 --lock-verified`, 그 밖의 변경은 `propose-spec`을 쓰세요."
                ),
                exit_code=2,
                details={"id": nid, "field": "epistemic", "before": basis.get("epistemic"), "attempted": merged.get("epistemic")},
            )

    # 2. In executing/revising_spec, a patch may not move a node into the Spec zone or turn it into an H2
    #    (new Spec/H2 nodes go through propose-spec -> signoff-spec, which seals them).
    guard_frozen_structure(phase, basis, merged)
    guard_reserved_kind(basis, merged)

    # 3. Even during grilling, if a node was already marked locked by user feedback, don't silently alter its core spec without unlock_reason
    if phase == "grilling" and basis.get("epistemic") == "locked" and not allow_unlock:
        for field in ("title", "summary", "gate", "zone"):
            if field in incoming and merged.get(field) != basis.get(field):
                raise BoardError(
                    "GRILL_LOCKED_NODE",
                    (
                        f"이미 확정(locked)된 노드 '{nid}'의 '{field}'를 바꾸려면 패치 항목에 "
                        "\"unlock_reason\": \"사용자 지시 요약\"을 명시해야 합니다."
                    ),
                    exit_code=2,
                )
    return merged


def create_new_node(board: dict[str, Any], raw: dict[str, Any], index_fallback: int) -> dict[str, Any]:
    node = normalize_and_validate_node(raw, index_fallback=index_fallback)
    guard_frozen_structure(board.get("phase", "grilling"), None, node)
    guard_reserved_kind(None, node)
    return node


def merge_node_patch(existing: dict[str, Any], patch_item: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(existing)
    for k, v in patch_item.items():
        if k == "unlock_reason":
            continue
        merged[k] = v
    return normalize_and_validate_node(merged, index_fallback=0)


def archive_previous_board_files(paths: dict[str, Path]) -> dict[str, str] | None:
    """Move old snapshots/seal and spec archives into _reset_<timestamp>/ subfolders (kept, not deleted)."""
    groups: list[tuple[Path, list[Path]]] = []
    for key in ("history", "specs_dir"):
        d = paths[key]
        if d.is_dir():
            files = [p for p in d.iterdir() if p.is_file()]
            if files:
                # move the seal last so a failed move leaves the old board as intact as possible
                files.sort(key=lambda p: (p.name == "locked_seal.json", p.name))
                groups.append((d, files))
    if not groups:
        return None
    stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    name = f"_reset_{stamp}"
    suffix = 1
    while any((d / name).exists() for d, _ in groups):
        name = f"_reset_{stamp}_{suffix}"
        suffix += 1
    moved: list[tuple[Path, Path]] = []
    result: dict[str, str] = {}
    try:
        for d, files in groups:
            dest = d / name
            dest.mkdir(parents=True)
            for p in files:
                replace_with_retry(p, dest / p.name)
                moved.append((dest / p.name, p))
            result["history" if d == paths["history"] else "specs"] = str(dest)
    except OSError as exc:
        for new_path, old_path in reversed(moved):
            try:
                replace_with_retry(new_path, old_path)
            except OSError:
                pass
        raise BoardError("IO_ERROR", f"이전 보드 이력을 백업 폴더로 옮기지 못했습니다: {exc}", exit_code=1) from exc
    return result


def cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    paths = board_paths(board_dir)
    board_exists = paths["board"].exists()
    if board_exists and not args.force:
        raise BoardError(
            "BOARD_ALREADY_EXISTS",
            f"이미 board.json이 존재합니다: {paths['board']} (덮어쓰려면 --force)",
            exit_code=2,
        )

    frozen_reasons: list[str] = []
    if paths["seal"].exists():
        frozen_reasons.append("locked_seal.json 봉인 파일이 있습니다")
    if board_exists:
        try:
            old_board = load_board(board_dir)
        except BoardError:
            old_board = None
        if old_board is not None:
            if old_board.get("phase", "grilling") != "grilling":
                frozen_reasons.append(f"phase={old_board.get('phase')} (Spec {old_board.get('spec_version')})")
            if old_board.get("spec_history"):
                frozen_reasons.append("spec_history에 동결 이력이 있습니다")
    if frozen_reasons and not getattr(args, "reset_frozen", False):
        raise BoardError(
            "INIT_FROZEN_BOARD",
            (
                "이미 Spec이 동결(freeze)된 보드라서 init으로 덮어쓸 수 없습니다. "
                "동결된 Spec을 바꾸려면 `propose-spec`을 쓰고, 정말로 보드를 처음부터 다시 만들려면 "
                "사용자 확인 후 `--force --reset-frozen`을 함께 주세요 (이전 이력은 백업 폴더로 옮겨집니다)."
            ),
            exit_code=2,
            details={"reasons": frozen_reasons},
        )

    initial_nodes: list[dict[str, Any]] = []
    title = args.title or "새 연구/개발 보드"
    domain = args.domain or "research"

    if args.from_json:
        payload = read_json_input(args.from_json)
        if isinstance(payload, dict):
            title = payload.get("title") or title
            domain = payload.get("domain") or domain
            raw_nodes = payload.get("nodes") or []
        elif isinstance(payload, list):
            raw_nodes = payload
        else:
            raise BoardError("INVALID_INIT_PAYLOAD", "--from-json 입력은 객체 또는 노드 배열이어야 합니다.")
        if not isinstance(raw_nodes, list):
            raise BoardError("INVALID_INIT_PAYLOAD", "--from-json 입력의 nodes는 배열이어야 합니다.")
        for idx, item in enumerate(raw_nodes):
            initial_nodes.append(normalize_and_validate_node(item, index_fallback=idx))

    if domain not in VALID_DOMAINS:
        raise BoardError("INVALID_DOMAIN", f"유효하지 않은 domain={domain!r}")

    # Old snapshots/seal/spec archives are moved aside so they cannot shadow the new board's history.
    backup = archive_previous_board_files(paths)

    board: dict[str, Any] = {
        "schema_version": "1.0",
        "title": str(title),
        "domain": domain,
        "phase": "grilling",
        "spec_version": "v0.1-draft",
        "revision": 1,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "spec_history": [],
        "active_proposal": None,
        "nodes": initial_nodes,
    }

    warnings = save_board_and_projections(board_dir, board, "init", f"보드 초기화: {title}")
    return {
        "ok": True,
        "action": "init",
        "board_dir": str(board_dir),
        "revision": 1,
        "phase": board["phase"],
        "spec_version": board["spec_version"],
        "node_count": len(board["nodes"]),
        "previous_history_backup": backup,
        "warnings": warnings,
    }


def apply_kill_to_node(
    board_dir: Path,
    board: dict[str, Any],
    target: dict[str, Any],
    reason: str,
    rev: int,
    seal_nodes: dict[str, Any] | None = None,
) -> None:
    # Block killing sealed locked nodes directly
    if seal_nodes is None:
        seal_nodes = sealed_node_map(board_dir)
    if target["id"] in seal_nodes:
        raise BoardError(
            "LOCKED_KILL_DENIED",
            f"동결된 노드 '{target['id']}'는 patch로 기각(kill)할 수 없습니다 (`propose-spec` 사용).",
            exit_code=2,
        )
    target["original_zone"] = target.get("original_zone") or target.get("zone")
    target["zone"] = "killed"
    target["kind"] = "killed"
    target["killed_reason"] = reason or "기각됨"
    target["killed_at_rev"] = rev


def payload_list(payload: dict[str, Any], key: str, code: str) -> list[Any]:
    val = payload.get(key)
    if val is None:
        return []
    if not isinstance(val, list):
        raise BoardError(code, f"`{key}`는 배열이어야 합니다.")
    return val


RESOLVE_ACTIONS = ("lock", "test", "kill", "answer")


def validate_patch_payload(payload: Any) -> tuple[list[Any], list[Any], list[Any]]:
    if not isinstance(payload, dict):
        raise BoardError("INVALID_PATCH", "패치 입력은 JSON 객체여야 합니다 (`upsert`, `resolve`, `kill`).")
    if "active_proposal" in payload:
        raise BoardError(
            "PROPOSAL_LOCKED",
            "active_proposal은 patch로 바꿀 수 없습니다 (`propose-spec` / `signoff-spec` / `reject-spec` 사용).",
            exit_code=2,
        )
    upserts = payload_list(payload, "upsert", "INVALID_UPSERT_ITEM")
    resolves = payload_list(payload, "resolve", "INVALID_RESOLVE_ITEM")
    kills = payload_list(payload, "kill", "INVALID_KILL_ITEM")
    for item in upserts:
        if not isinstance(item, dict) or not str(item.get("id") or "").strip():
            raise BoardError("INVALID_UPSERT_ITEM", "upsert 항목은 id가 있는 JSON 객체여야 합니다.")
    for res in resolves:
        if not isinstance(res, dict) or not str(res.get("id") or "").strip() or not res.get("action"):
            raise BoardError("INVALID_RESOLVE_ITEM", "resolve 항목에는 id와 action(lock|test|kill|answer)이 필요합니다.")
        if str(res["action"]).strip() not in RESOLVE_ACTIONS:
            raise BoardError("INVALID_RESOLVE_ACTION", f"알 수 없는 resolve action={res['action']!r} (lock|test|kill|answer)")
        for sub in payload_list(res, "apply_to", "INVALID_RESOLVE_ITEM"):
            if not isinstance(sub, dict) or not str(sub.get("id") or "").strip():
                raise BoardError("INVALID_RESOLVE_ITEM", "resolve.apply_to 항목은 id가 있는 JSON 객체여야 합니다.")
        if res.get("create_h3") is not None and not isinstance(res.get("create_h3"), dict):
            raise BoardError("INVALID_CREATE_H3", "resolve.create_h3는 JSON 객체여야 합니다.")
    for kitem in kills:
        if not (isinstance(kitem, str) and kitem.strip()) and not (isinstance(kitem, dict) and kitem.get("id")):
            raise BoardError("INVALID_KILL_ITEM", "kill 항목은 노드 ID 문자열 또는 {id, reason} 객체여야 합니다.")
    return upserts, resolves, kills


def cmd_patch(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    board = load_board(board_dir)
    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError(
            "SPEC_MUTATION_DETECTED",
            "기존 동결(Locked) 노드에 비정상적인 외부 변조가 감지되었습니다. 변조를 복구하기 전에는 패치할 수 없습니다.",
            exit_code=2,
            details=tamper,
        )

    payload = read_json_input(args.file)
    upserts, resolves, kills = validate_patch_payload(payload)

    next_rev = int(board.get("revision", 1)) + 1
    phase = board.get("phase", "grilling")
    node_map: dict[str, dict[str, Any]] = {n["id"]: n for n in board.get("nodes", [])}
    original_map = copy.deepcopy(node_map)  # lock rules are judged against the pre-patch state
    seal_nodes = sealed_node_map(board_dir)
    touched: list[str] = []

    def edit_existing(nid: str, incoming: dict[str, Any], allow_unlock: bool) -> None:
        node_map[nid] = enforce_patch_lock_rules(
            board_dir,
            board,
            node_map[nid],
            incoming,
            allow_unlock=allow_unlock,
            original=original_map.get(nid),
            seal_nodes=seal_nodes,
        )

    if payload.get("title"):
        board["title"] = str(payload["title"]).strip()

    # 1. Process `upsert`
    for idx, item in enumerate(upserts):
        nid = str(item["id"]).strip()
        guard_not_active_proposal(board, nid, "upsert")
        if nid in node_map:
            edit_existing(nid, item, bool(item.get("unlock_reason")))
        else:
            node_map[nid] = create_new_node(board, item, len(node_map) + idx)
        touched.append(nid)

    # 2. Process `resolve` (convenience macro for resolving Grill Pins / Assumptions!)
    for res in resolves:
        rid = str(res["id"]).strip()
        action = str(res["action"]).strip()
        note = str(res.get("note", "")).strip()
        choice = str(res.get("choice", "")).strip()
        if rid not in node_map:
            raise BoardError("NODE_NOT_FOUND", f"resolve 대상 노드가 없습니다: {rid}")
        guard_not_active_proposal(board, rid, "resolve")

        # Optional secondary updates triggered by choosing an option (same lock rules as upsert)
        for sub_patch in res.get("apply_to") or []:
            sid = str(sub_patch.get("id", "")).strip()
            guard_not_active_proposal(board, sid, "resolve.apply_to")
            if sid in node_map:
                edit_existing(sid, sub_patch, bool(sub_patch.get("unlock_reason")))
            else:
                node_map[sid] = create_new_node(board, sub_patch, len(node_map))
            touched.append(sid)

        # Optional creation of an H3 verification task when promoting to To-Be-Tested
        created_h3_id: str | None = None
        if res.get("create_h3") is not None:
            h3_raw = dict(res["create_h3"])
            if h3_raw.get("zone") not in (None, "milestone") or h3_raw.get("kind") not in (None, "h3"):
                raise BoardError(
                    "INVALID_CREATE_H3",
                    "create_h3는 Milestone H3 노드만 만들 수 있습니다 (zone: milestone, kind: h3).",
                )
            h3_raw["zone"] = "milestone"
            h3_raw["kind"] = "h3"
            h3_raw.setdefault("epistemic", "to_be_tested")
            h3_raw.setdefault("exec_status", "pending")
            if str(h3_raw.get("id", "")).strip() in node_map:
                raise BoardError("CREATE_H3_ID_EXISTS", f"create_h3의 id가 이미 보드에 있습니다: {h3_raw.get('id')}")
            target = node_map[rid]
            links = list(h3_raw.get("links") or [])
            anchor_target = target.get("anchor") or (rid if target.get("zone") != "grill" else None)
            if anchor_target and not any(
                (isinstance(l, dict) and l.get("to") == anchor_target) for l in links
            ):
                links.append({"to": anchor_target, "kind": "verifies"})
            h3_raw["links"] = links
            h3_node = create_new_node(board, h3_raw, len(node_map))
            node_map[h3_node["id"]] = h3_node
            created_h3_id = h3_node["id"]
            touched.append(created_h3_id)

        target = node_map[rid]  # re-read: apply_to may have replaced the node object
        unlock = bool(res.get("unlock_reason"))
        if action == "lock":
            if target.get("zone") == "grill":
                reason_str = f"결정 완료{f' (선택: {choice})' if choice else ''}{f': {note}' if note else ''}"
                apply_kill_to_node(board_dir, board, target, reason_str, next_rev, seal_nodes)
            else:
                incoming: dict[str, Any] = {"epistemic": "locked"}
                if note:
                    sealed_fields = (seal_nodes.get(rid) or {}).get("fields") or {}
                    if "body" in sealed_fields:
                        # body is sealed: keep the note outside the seal instead of mutating the frozen body
                        prev = str(target.get("resolution_note") or "")
                        incoming["resolution_note"] = (prev + "\n" + note).strip()
                    else:
                        incoming["body"] = (target.get("body", "") + f"\n\n- **확정 메모**: {note}").strip()
                edit_existing(rid, incoming, unlock)
        elif action == "answer":
            reason_str = f"심문 응답 반영{f' (선택: {choice})' if choice else ''}{f': {note}' if note else ''}"
            apply_kill_to_node(board_dir, board, target, reason_str, next_rev, seal_nodes)
        elif action == "test":
            if target.get("zone") == "grill":
                anchor_id = target.get("anchor")
                if anchor_id and anchor_id in node_map and node_map[anchor_id].get("epistemic") == "assumption":
                    edit_existing(anchor_id, {"epistemic": "to_be_tested"}, False)
                    touched.append(anchor_id)
                reason_str = f"실험/검증 태스크로 승격{f' ({created_h3_id})' if created_h3_id else ''}{f': {note}' if note else ''}"
                apply_kill_to_node(board_dir, board, node_map[rid], reason_str, next_rev, seal_nodes)
            else:
                edit_existing(rid, {"epistemic": "to_be_tested"}, unlock)
                if created_h3_id and not any(l["to"] == rid for l in node_map[created_h3_id]["links"]):
                    node_map[created_h3_id]["links"].append({"to": rid, "kind": "verifies"})
        elif action == "kill":
            apply_kill_to_node(board_dir, board, target, note or "사용자 피드백으로 기각", next_rev, seal_nodes)
        touched.append(rid)

    # 3. Process `kill`
    for kitem in kills:
        if isinstance(kitem, str):
            kid, kreason, hard = kitem.strip(), "기각됨", False
        else:
            kid = str(kitem["id"]).strip()
            kreason = str(kitem.get("reason", "기각됨")).strip()
            hard = bool(kitem.get("hard_delete", False))
        if kid not in node_map:
            raise BoardError("NODE_NOT_FOUND", f"kill 대상 노드가 없습니다: {kid}")
        guard_not_active_proposal(board, kid, "kill")
        if hard and phase == "grilling":
            del node_map[kid]
        else:
            apply_kill_to_node(board_dir, board, node_map[kid], kreason, next_rev, seal_nodes)
        touched.append(kid)

    board["nodes"] = list(node_map.values())
    board["revision"] = next_rev
    summary = args.summary or payload.get("summary") or f"노드 패치 ({len(set(touched))}개)"
    warnings = save_board_and_projections(board_dir, board, "patch", str(summary))
    readiness = evaluate_freeze_readiness(board)

    return {
        "ok": True,
        "action": "patch",
        "revision": next_rev,
        "phase": board["phase"],
        "touched": sorted(set(touched)),
        "freeze_ready": readiness["ready"],
        "freeze_blockers": readiness["blockers"],
        "warnings": warnings,
    }


def cmd_freeze(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    paths = board_paths(board_dir)
    board = load_board(board_dir)
    phase = board.get("phase", "grilling")
    if phase != "grilling":
        raise BoardError(
            "FREEZE_PHASE_DENIED",
            (
                f"freeze는 초기 심문(grilling) 단계에서만 쓸 수 있습니다 (현재 phase={phase}, Spec {board.get('spec_version')}). "
                "동결된 Spec을 바꾸려면 `propose-spec`으로 변경 제안서를 올리고 사용자의 승인(`signoff-spec`)을 받으세요."
            ),
            exit_code=2,
        )
    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "동결 전 변조된 Locked 노드가 감지되었습니다.", exit_code=2, details=tamper)

    readiness = evaluate_freeze_readiness(board)
    if not readiness["ready"]:
        raise BoardError(
            "FREEZE_GATE_BLOCKED",
            "종료 게이트(Freeze Gate) 조건을 만족하지 못해 Spec을 동결할 수 없습니다:\n- "
            + "\n- ".join(readiness["blockers"]),
            exit_code=2,
            details=readiness,
        )

    version = args.version or ("v1.0" if str(board.get("spec_version", "")).endswith("draft") else board["spec_version"])
    version = str(version).strip()
    ensure_version_unused(board, paths, version)
    reason = args.reason or "초기 Grill 심문 완료 및 Spec 동결"

    for n in board.get("nodes", []):
        if n.get("zone") == "killed":
            continue
        if n.get("zone") == "spec" and n.get("epistemic") != "to_be_tested":
            n["epistemic"] = "locked"
        elif n.get("zone") == "milestone" and n.get("kind") == "h2" and n.get("epistemic") != "to_be_tested":
            n["epistemic"] = "locked"

    board["phase"] = "executing"
    board["spec_version"] = version
    board["revision"] = int(board.get("revision", 1)) + 1
    board.setdefault("spec_history", []).append({
        "version": version,
        "frozen_at": now_iso(),
        "reason": reason,
    })

    warnings = save_board_and_projections(
        board_dir,
        board,
        f"freeze_{version}",
        f"Spec {version} 동결: {reason}",
        update_seal=True,
        archive_spec_version=version,
    )
    return {
        "ok": True,
        "action": "freeze",
        "revision": board["revision"],
        "phase": board["phase"],
        "spec_version": version,
        "warnings": warnings,
    }


# Display order of fields in proposal change lines
CHANGE_FIELD_ORDER = (
    "zone", "kind", "epistemic", "exec_status", "parent", "anchor", "group", "order", "title", "summary",
    "gate", "branch_on_fail", "body", "links", "options", "evidence", "thread", "recommendation", "ask",
)


def _ordered_fields(keys: set[str]) -> list[str]:
    rank = {k: i for i, k in enumerate(CHANGE_FIELD_ORDER)}
    return sorted((k for k in keys if k != "id"), key=lambda k: (rank.get(k, len(rank)), k))


def _is_empty_value(v: Any) -> bool:
    return v is None or (isinstance(v, (str, list, dict)) and len(v) == 0)


def format_change_value(v: Any) -> str:
    if _is_empty_value(v):
        return "(없음)"
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return re.sub(r"\s*\n\s*", " ⏎ ", s.strip())


def _freeze_epistemic(node: dict[str, Any]) -> None:
    if (node.get("zone") == "spec" or is_h2_node(node)) and node.get("epistemic") != "to_be_tested":
        node["epistemic"] = "locked"


PROPOSAL_REASON_SOFT_LIMIT = 120
PROPOSAL_DIGEST_MAX_ITEMS = 3


def shorten_text(text: Any, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def proposal_change_digest(changes: list[dict[str, Any]]) -> str:
    """One short line for the proposal bubble, e.g. '변경 4건: S2.gate, M3.title, D2(폐기) 외 1건'."""
    op_suffix = {"add": "(추가)", "kill": "(폐기)"}
    names: list[str] = []
    for ch in changes:
        tid = ch.get("target_id", "?")
        if ch.get("op") == "update":
            fields = list((ch.get("after") or {}).keys())
            names.append(f"{tid}.{fields[0]}" if len(fields) == 1 else f"{tid}({len(fields)}개 필드)")
        else:
            names.append(f"{tid}{op_suffix.get(ch.get('op'), '')}")
    shown = ", ".join(names[:PROPOSAL_DIGEST_MAX_ITEMS])
    rest = len(names) - PROPOSAL_DIGEST_MAX_ITEMS
    return f"변경 {len(names)}건: {shown}" + (f" 외 {rest}건" if rest > 0 else "")


def simulate_proposal_change(
    node_map: dict[str, dict[str, Any]], change: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compute the node signoff-spec will write for one change, plus its display diff.

    Returns (result_node, {"before": {...} | None, "after": {...}, "lines": [...]}). Used by both
    propose-spec (to build the card and hash) and signoff-spec (to verify and apply), so the card
    always shows exactly what will be applied.
    """
    op = change["op"]
    tid = change["target_id"]
    patch = change.get("patch") or {}
    current = node_map.get(tid)
    if op in {"update", "kill"} and current is None:
        raise BoardError("PROPOSAL_TARGET_NOT_FOUND", f"변경 대상 노드가 보드에 없습니다: {tid}")
    if op == "add" and current is not None:
        raise BoardError("PROPOSAL_TARGET_EXISTS", f"추가하려는 노드 ID가 이미 존재합니다: {tid}")
    if op == "kill" and current.get("zone") == "killed":
        raise BoardError("INVALID_PROPOSAL_CHANGE", f"이미 기각(killed)된 노드입니다: {tid}")

    before: dict[str, Any] | None
    if op == "update":
        result = merge_node_patch(current, patch)
        _freeze_epistemic(result)
        keys = _ordered_fields(set(current) | set(result))
        changed = [
            k
            for k in keys
            if current.get(k) != result.get(k) and not (_is_empty_value(current.get(k)) and _is_empty_value(result.get(k)))
        ]
        before = {k: current.get(k) for k in changed}
        after = {k: result.get(k) for k in changed}
    elif op == "add":
        raw = dict(patch)
        raw["id"] = tid
        raw.setdefault("zone", "spec")
        raw.setdefault("epistemic", "locked")
        result = normalize_and_validate_node(raw, index_fallback=0)
        _freeze_epistemic(result)
        before = None
        after = {k: result[k] for k in _ordered_fields(set(result)) if k != "order" and not _is_empty_value(result[k])}
    else:  # kill
        result = copy.deepcopy(current)
        result["original_zone"] = current.get("zone")
        result["zone"] = "killed"
        result["kind"] = "killed"
        before = {"zone": current.get("zone"), "kind": current.get("kind")}
        after = {"zone": "killed", "kind": "killed"}

    guard_reserved_kind(current, result)
    lines = [
        f"{tid}.{k}: {format_change_value(before.get(k)) if before is not None else '(없음)'} → {format_change_value(v)}"
        for k, v in after.items()
    ]
    if not lines:
        raise BoardError("INVALID_PROPOSAL_CHANGE", f"변경 항목 '{tid}'({op})에 실제로 바뀌는 내용이 없습니다.")
    return result, {"before": before, "after": after, "lines": lines}


def cmd_propose_spec(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    paths = board_paths(board_dir)
    board = load_board(board_dir)
    if board.get("phase") == "grilling":
        raise BoardError(
            "NOT_FROZEN_YET",
            "아직 초기 심문(grilling) 단계이므로 propose-spec 대신 `patch`로 바로 수정한 뒤 `freeze`하세요.",
            exit_code=2,
        )
    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "변조된 Locked 노드가 감지되었습니다.", exit_code=2, details=tamper)

    payload = read_json_input(args.file)
    if not isinstance(payload, dict) or not isinstance(payload.get("changes"), list) or not payload["changes"]:
        raise BoardError("INVALID_PROPOSAL", "제안서 JSON에는 최소 1개 이상의 `changes` 배열이 필요합니다.")
    grill_pins = payload_list(payload, "grill_pins", "INVALID_PROPOSAL")
    impacted_raw = payload_list(payload, "impacted_nodes", "INVALID_PROPOSAL")

    to_ver = str(args.to_version or "").strip()
    ensure_version_unused(board, paths, to_ver)

    node_map = {n["id"]: n for n in board.get("nodes", [])}
    normalized_changes: list[dict[str, Any]] = []
    impacted: set[str] = set(str(x).strip() for x in impacted_raw if str(x).strip())
    seen_targets: set[str] = set()

    for idx, ch in enumerate(payload["changes"]):
        if not isinstance(ch, dict):
            raise BoardError("INVALID_PROPOSAL_CHANGE", "각 change 항목은 JSON 객체여야 합니다.")
        op = ch.get("op")
        tid = str(ch.get("target_id", "")).strip()
        if op not in {"update", "add", "kill"} or not tid:
            raise BoardError("INVALID_PROPOSAL_CHANGE", "각 change 항목은 op(update|add|kill)와 target_id가 필요합니다.")
        if tid in seen_targets:
            raise BoardError("PROPOSAL_DUPLICATE_TARGET", f"한 제안서 안에서 같은 노드를 두 번 바꿀 수 없습니다: {tid}")
        seen_targets.add(tid)
        raw_patch = ch.get("patch") or {}
        if not isinstance(raw_patch, dict):
            raise BoardError("INVALID_PROPOSAL_CHANGE", f"change '{tid}'의 patch는 JSON 객체여야 합니다.")
        patch = {k: v for k, v in raw_patch.items() if k not in ("id", "unlock_reason")}
        if op == "add" and patch.get("order") is None:
            patch["order"] = (len(node_map) + idx + 1) * 10  # fixed at proposal time so signoff reproduces it
        if op == "kill":
            patch = {}
        change: dict[str, Any] = {
            "op": op,
            "target_id": tid,
            "patch": patch,
            "reason": str(ch.get("reason") or "").strip(),
        }
        _, effect = simulate_proposal_change(node_map, change)
        change.update(effect)
        normalized_changes.append(change)
        impacted.add(tid)

    from_ver = board.get("spec_version", "v1.0")
    prop_id = f"P{int(board.get('revision', 1)) + 1}"
    evidence_ref = str(args.evidence or payload.get("evidence_ref") or "")
    proposal: dict[str, Any] = {
        "id": prop_id,
        "from_version": from_ver,
        "to_version": to_ver,
        "reason": args.reason,
        "evidence_ref": evidence_ref,
        "impacted_nodes": sorted(impacted),
        "changes": normalized_changes,
        "created_at": now_iso(),
    }
    proposal["content_sha256"] = compute_proposal_hash(proposal)

    # Remove any previous auto-generated proposal pin card before adding the new one
    board["nodes"] = [
        n for n in board.get("nodes", []) if not (n.get("zone") == "grill" and n.get("kind") == "proposal")
    ]
    first_anchor = normalized_changes[0]["target_id"] if normalized_changes[0]["target_id"] in node_map else None
    change_lines: list[str] = []
    for ch in normalized_changes:
        change_lines.extend(f"- {line}" for line in ch["lines"])
        if ch["reason"]:
            change_lines.append(f"  - 사유({ch['target_id']}): {ch['reason']}")

    prop_card = normalize_and_validate_node({
        "id": prop_id,
        "zone": "grill",
        "kind": "proposal",
        "epistemic": "grill",
        "anchor": first_anchor,
        "title": f"Spec 변경 제안 ({from_ver} → {to_ver})",
        "summary": args.reason,
        # The bubble stays short (what + why); the full change list lives in the drawer (body).
        "thread": [shorten_text(args.reason, PROPOSAL_REASON_SOFT_LIMIT), proposal_change_digest(normalized_changes)],
        "recommendation": f"{to_version_label(to_ver)}로 개정을 추천합니다. 전체 변경 내역은 아래 '전체 변경 내역 보기'를 펼쳐 확인하세요.",
        "ask": "이대로 승인할까요, 아니면 조정할 점이 있나요?",
        "links": [{"to": nid, "kind": "impacts"} for nid in sorted(impacted) if nid in node_map],
        "body": (
            f"### 변경 사유\n{args.reason}\n\n"
            f"### 근거 데이터\n{evidence_ref or '명시되지 않음'}\n\n"
            f"### 제안 변경 내역 (승인 시 그대로 적용)\n" + "\n".join(change_lines) + "\n\n"
            f"`content_sha256: {proposal['content_sha256']}`"
        ),
    })
    board["nodes"].append(prop_card)

    # Also allow optional extra Grill Pins inside proposal payload
    for g_raw in grill_pins:
        if not isinstance(g_raw, dict):
            raise BoardError("INVALID_PROPOSAL", "grill_pins 항목은 JSON 객체여야 합니다.")
        g = dict(g_raw)
        if g.get("zone") not in (None, "grill") or g.get("kind") not in (None, "grill_pin"):
            raise BoardError("INVALID_PROPOSAL", "grill_pins 항목은 zone: grill, kind: grill_pin 질문 말풍선만 허용됩니다.")
        g["zone"] = "grill"
        g["kind"] = "grill_pin"
        board["nodes"].append(normalize_and_validate_node(g))

    board["active_proposal"] = proposal
    board["phase"] = "revising_spec"
    board["revision"] = int(board.get("revision", 1)) + 1

    # Record the proposal hash in the seal too (node entries untouched), so direct edits are caught.
    seal = read_seal(board_dir) or build_locked_seal(board)
    seal["active_proposal_sha256"] = proposal["content_sha256"]
    seal["revision"] = board["revision"]

    warnings = save_board_and_projections(
        board_dir,
        board,
        f"propose_{to_ver}",
        f"Spec 변경 제안 ({from_ver} → {to_ver}): {args.reason}",
        seal_data=seal,
    )
    # Nudge the agent toward approval requests a person can actually read.
    reason_len = len(" ".join(str(args.reason or "").split()))
    if reason_len > PROPOSAL_REASON_SOFT_LIMIT:
        warnings.append(
            f"--reason가 {reason_len}자로 깁니다. 말풍선에는 {PROPOSAL_REASON_SOFT_LIMIT}자까지만 보이니 한 문장으로 줄이고, 자세한 근거는 --evidence 파일에 두세요."
        )
    if len(normalized_changes) > PROPOSAL_DIGEST_MAX_ITEMS:
        warnings.append(
            f"변경이 {len(normalized_changes)}건입니다. 사람이 한 번에 판단하기 어려우니 결정 단위로 제안을 나누는 것을 고려하세요."
        )
    return {
        "ok": True,
        "action": "propose-spec",
        "proposal_id": prop_id,
        "revision": board["revision"],
        "phase": board["phase"],
        "from_version": from_ver,
        "to_version": to_ver,
        "content_sha256": proposal["content_sha256"],
        "warnings": warnings,
    }


def to_version_label(ver: str) -> str:
    return ver if ver.startswith("v") else f"v{ver}"


def cmd_signoff_spec(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    paths = board_paths(board_dir)
    board = load_board(board_dir)
    proposal = board.get("active_proposal")
    if not proposal:
        raise BoardError("NO_ACTIVE_PROPOSAL", "승인할 활성 Spec 변경 제안서(active_proposal)가 없습니다.", exit_code=2)

    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "승인 전 변조된 Locked 노드가 감지되었습니다.", exit_code=2, details=tamper)

    stored_hash = proposal.get("content_sha256") if isinstance(proposal, dict) else None
    if not stored_hash or compute_proposal_hash(proposal) != stored_hash:
        raise BoardError(
            "PROPOSAL_HASH_MISMATCH",
            (
                "제안서(active_proposal)의 SHA-256이 propose-spec 시점과 다르거나 없습니다. "
                "사용자가 본 카드와 다른 내용이 적용될 수 있으므로 승인할 수 없습니다. `reject-spec` 후 다시 `propose-spec`하세요."
            ),
            exit_code=2,
        )
    to_ver = str(proposal["to_version"])
    ensure_version_unused(board, paths, to_ver)

    # Ensure no other unresolved non-proposal grill pins block sign-off
    other_grills = [
        n["id"]
        for n in board.get("nodes", [])
        if n.get("zone") == "grill" and n.get("kind") != "proposal"
    ]
    if other_grills:
        raise BoardError(
            "OPEN_GRILL_PINS_REMAIN",
            f"제안서 외에 아직 해소되지 않은 Grill Pin이 남아 있습니다: {', '.join(other_grills)}",
            exit_code=2,
        )

    next_rev = int(board.get("revision", 1)) + 1
    # Remove the proposal grill card
    board["nodes"] = [
        n for n in board.get("nodes", []) if not (n.get("zone") == "grill" and n.get("kind") == "proposal")
    ]
    node_map = {n["id"]: n for n in board["nodes"]}

    # Re-derive every change from the current board; apply only if it matches what the card showed.
    results: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for ch in proposal.get("changes", []):
        try:
            result, effect = simulate_proposal_change(node_map, ch)
        except BoardError as err:
            raise BoardError(
                "PROPOSAL_STALE",
                f"제안 이후 대상 노드가 바뀌어 제안 내용을 그대로 적용할 수 없습니다 ({err.message}). `reject-spec` 후 다시 제안하세요.",
                exit_code=2,
            ) from err
        if effect != {k: ch.get(k) for k in ("before", "after", "lines")}:
            raise BoardError(
                "PROPOSAL_STALE",
                f"제안 이후 '{ch.get('target_id')}' 노드가 바뀌어 카드에 표시된 변경과 실제 적용 결과가 달라집니다. `reject-spec` 후 다시 제안하세요.",
                exit_code=2,
                details={"target_id": ch.get("target_id"), "expected": ch.get("after"), "actual": effect["after"]},
            )
        results.append((ch, result))

    for ch, result in results:
        if ch["op"] == "kill":
            result["killed_reason"] = f"Spec {proposal['to_version']} 개정 승인으로 폐기: {proposal['reason']}"
            result["killed_at_rev"] = next_rev
        node_map[ch["target_id"]] = result

    reason = proposal["reason"] + (f" (승인 메모: {args.note})" if args.note else "")

    board["nodes"] = list(node_map.values())
    board["spec_version"] = to_ver
    board["phase"] = "executing"
    board["active_proposal"] = None
    board["revision"] = next_rev
    board.setdefault("spec_history", []).append({
        "version": to_ver,
        "frozen_at": now_iso(),
        "reason": reason,
        "evidence_ref": proposal.get("evidence_ref", ""),
        "content_sha256": stored_hash,
    })

    warnings = save_board_and_projections(
        board_dir,
        board,
        f"signoff_{to_ver}",
        f"Spec {to_ver} 승인 및 재동결: {reason}",
        update_seal=True,
        archive_spec_version=to_ver,
    )
    return {
        "ok": True,
        "action": "signoff-spec",
        "revision": next_rev,
        "phase": board["phase"],
        "spec_version": to_ver,
        "warnings": warnings,
    }


def cmd_reject_spec(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    board = load_board(board_dir)
    proposal = board.get("active_proposal")
    if not proposal:
        raise BoardError("NO_ACTIVE_PROPOSAL", "기각할 활성 Spec 변경 제안서가 없습니다.", exit_code=2)
    if not isinstance(proposal, dict):
        proposal = {}

    # A tampered proposal may still be rejected (that is the recovery path); any other tamper blocks.
    tamper = [v for v in check_tamper(board_dir, board) if v.get("code") != "PROPOSAL_TAMPERED"]
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "변조된 Locked 노드가 감지되었습니다.", exit_code=2, details=tamper)

    next_rev = int(board.get("revision", 1)) + 1
    prop_id = proposal.get("id")
    for n in board.get("nodes", []):
        if n["id"] == prop_id or (n.get("zone") == "grill" and n.get("kind") == "proposal"):
            n["original_zone"] = "grill"
            n["zone"] = "killed"
            n["kind"] = "killed"
            n["killed_reason"] = f"Spec 변경 제안({proposal.get('from_version')}→{proposal.get('to_version')}) 기각: {args.reason}"
            n["killed_at_rev"] = next_rev

    board["active_proposal"] = None
    board["phase"] = "executing"
    board["revision"] = next_rev

    seal = read_seal(board_dir)
    if seal is not None:
        seal.pop("active_proposal_sha256", None)
        seal["revision"] = next_rev

    warnings = save_board_and_projections(
        board_dir,
        board,
        f"reject_{prop_id}",
        f"Spec 변경 제안 기각: {args.reason}",
        seal_data=seal,
    )
    return {
        "ok": True,
        "action": "reject-spec",
        "revision": next_rev,
        "phase": board["phase"],
        "spec_version": board["spec_version"],
        "warnings": warnings,
    }


def cmd_complete_h2(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    board = load_board(board_dir)
    if board.get("phase") == "grilling":
        raise BoardError("NOT_EXECUTING", "Spec이 동결(freeze)되기 전에는 H2 완료 아카이브를 수행할 수 없습니다.", exit_code=2)

    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "변조된 Locked 노드가 감지되었습니다.", exit_code=2, details=tamper)

    h2_id = args.h2_id.strip()
    node_map = {n["id"]: n for n in board.get("nodes", [])}
    if h2_id not in node_map:
        raise BoardError("NODE_NOT_FOUND", f"H2 노드를 찾을 수 없습니다: {h2_id}")
    h2 = node_map[h2_id]
    if h2.get("zone") != "milestone" or h2.get("kind") != "h2":
        raise BoardError("NOT_H2_NODE", f"노드 '{h2_id}'는 Milestone H2 노드가 아닙니다.")
    if h2.get("exec_status") == "archived" or h2.get("evidence") is not None:
        raise BoardError(
            "H2_ALREADY_ARCHIVED",
            (
                f"H2 '{h2_id}'는 이미 완료되어 증거(evidence)가 동결되어 있습니다. 봉인된 증거는 다시 쓸 수 없습니다. "
                "결과 해석을 바꿔야 한다면 `propose-spec`으로 제안하세요."
            ),
            exit_code=2,
            details={"exec_status": h2.get("exec_status"), "evidence": h2.get("evidence")},
        )

    children = [n for n in board.get("nodes", []) if n.get("parent") == h2_id and n.get("zone") == "milestone"]
    scope = {h2_id} | {c["id"] for c in children}
    open_pins = [n["id"] for n in board.get("nodes", []) if n.get("zone") == "grill" and n.get("anchor") in scope]
    proposal = board.get("active_proposal")
    if isinstance(proposal, dict) and any(ch.get("target_id") in scope for ch in proposal.get("changes") or []):
        if proposal.get("id") and proposal["id"] not in open_pins:
            open_pins.append(proposal["id"])
    if open_pins:
        raise BoardError(
            "H2_OPEN_GRILLS",
            (
                f"H2 '{h2_id}' 또는 하위 H3에 아직 열린 질문/제안 말풍선이 있어 완료할 수 없습니다: {', '.join(open_pins)}. "
                "H3가 아카이브되면 이 질문들이 보이지 않게 되므로, 먼저 `patch` resolve로 해소하거나 `signoff-spec`/`reject-spec`으로 닫으세요."
            ),
            exit_code=2,
            details={"open": open_pins},
        )

    failed_children = [c["id"] for c in children if c.get("exec_status") in {"failed", "blocked"}]
    if failed_children and not args.force:
        raise BoardError(
            "H3_NOT_CLEAN",
            f"하위 H3 중 실패/블록 상태인 항목이 있어 H2를 완료할 수 없습니다: {', '.join(failed_children)}",
            exit_code=2,
        )

    metrics: dict[str, str] = {}
    for m in args.metric or []:
        if "=" not in m:
            raise BoardError("INVALID_METRIC", f"--metric 형식은 KEY=VALUE여야 합니다: {m!r}")
        k, v = m.split("=", 1)
        metrics[k.strip()] = v.strip()

    h2["exec_status"] = "archived"
    h2["epistemic"] = "locked"
    h2["evidence"] = {
        "summary": args.summary.strip(),
        "metrics": metrics,
        "artifacts": [a.strip() for a in (args.artifact or []) if a.strip()],
        "completed_at": now_iso(),
    }

    # Compress child H3s into archived status so active context stays lean
    archived_h3: list[str] = []
    for c in children:
        c["exec_status"] = "archived"
        c["epistemic"] = "locked"
        archived_h3.append(c["id"])

    # If this H2 verified any to_be_tested Spec nodes and user passed --lock-verified, lock them too!
    locked_specs: list[str] = []
    if args.lock_verified:
        verified_ids = {l["to"] for l in h2.get("links", []) if l.get("kind") == "verifies"}
        for c in children:
            verified_ids.update(l["to"] for l in c.get("links", []) if l.get("kind") == "verifies")
        for vid in sorted(verified_ids):
            vnode = node_map.get(vid)
            if vnode and vnode.get("zone") == "spec" and vnode.get("epistemic") == "to_be_tested":
                vnode["epistemic"] = "locked"
                locked_specs.append(vid)

    board["revision"] = int(board.get("revision", 1)) + 1
    warnings = save_board_and_projections(
        board_dir,
        board,
        f"complete_{h2_id}",
        f"H2 완료 및 증거 동결 ({h2_id}): {args.summary.strip()}",
        update_seal=True,
    )
    return {
        "ok": True,
        "action": "complete-h2",
        "h2_id": h2_id,
        "archived_h3": archived_h3,
        "locked_verified_specs": locked_specs,
        "revision": board["revision"],
        "warnings": warnings,
    }


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    board = load_board(board_dir)
    tamper = check_tamper(board_dir, board)
    warnings = validate_board_structure(board)
    readiness = evaluate_freeze_readiness(board)

    active_nodes = [n for n in board.get("nodes", []) if n.get("zone") != "killed"]
    counts_by_epistemic = {e: 0 for e in sorted(VALID_EPISTEMIC)}
    for n in active_nodes:
        e = n.get("epistemic", "assumption")
        counts_by_epistemic[e] = counts_by_epistemic.get(e, 0) + 1

    h2_nodes = [n for n in active_nodes if n.get("zone") == "milestone" and n.get("kind") == "h2"]
    h3_active = [
        n
        for n in active_nodes
        if n.get("zone") == "milestone"
        and n.get("kind") == "h3"
        and n.get("exec_status") in {"pending", "active"}
    ]

    return {
        "ok": len(tamper) == 0,
        "title": board.get("title"),
        "domain": board.get("domain"),
        "phase": board.get("phase"),
        "spec_version": board.get("spec_version"),
        "revision": board.get("revision"),
        "tamper_detected": len(tamper) > 0,
        "tamper_violations": tamper,
        "epistemic_counts": counts_by_epistemic,
        "h2_total": len(h2_nodes),
        "h2_archived": sum(1 for n in h2_nodes if n.get("exec_status") == "archived"),
        "h3_active_or_pending": [n["id"] for n in h3_active],
        "active_proposal": board.get("active_proposal"),
        "freeze_ready": readiness["ready"],
        "freeze_blockers": readiness["blockers"],
        "warnings": warnings,
    }


def cmd_export(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    board = load_board(board_dir)
    paths = board_paths(board_dir)
    atomic_write_text(paths["spec_md"], render_spec_markdown(board))
    atomic_write_text(paths["milestone_md"], render_milestone_markdown(board))
    return {
        "ok": True,
        "action": "export",
        "spec_md": str(paths["spec_md"]),
        "milestone_md": str(paths["milestone_md"]),
    }


def cmd_serve(args: argparse.Namespace) -> int:
    serve_script = Path(__file__).resolve().with_name("serve.py")
    if not serve_script.exists():
        raise BoardError("SERVE_SCRIPT_MISSING", f"serve.py를 찾을 수 없습니다: {serve_script}", exit_code=1)
    import importlib.util

    spec = importlib.util.spec_from_file_location("grill_board_serve", serve_script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run_server(
        Path(args.board_dir).resolve(),
        host=args.host,
        port=args.port,
        open_browser=args.open,
    )


class JsonArgumentParser(argparse.ArgumentParser):
    """Report CLI usage errors through the same JSON envelope (exit 1) instead of argparse's exit 2."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise BoardError(
            "INVALID_ARGUMENTS",
            f"명령행 인자 오류: {message}",
            exit_code=1,
            details={"usage": self.format_usage().strip()},
        )


def build_parser() -> argparse.ArgumentParser:
    p = JsonArgumentParser(
        prog="board.py",
        description="grill-board: 2D 심문 보드 및 살아 있는 마일스톤 SSOT 게이트키퍼 CLI",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="새 보드 폴더 초기화")
    p_init.add_argument("board_dir", help="보드 데이터를 저장할 폴더 경로")
    p_init.add_argument("--title", default="새 연구/개발 보드", help="프로젝트/연구 제목")
    p_init.add_argument("--domain", default="research", choices=sorted(VALID_DOMAINS))
    p_init.add_argument("--from-json", help="초기 노드 JSON 파일 경로 ('-'면 stdin)")
    p_init.add_argument("--force", action="store_true", help="기존 board.json 덮어쓰기 (이전 이력은 .board_history/_reset_<시각>/로 백업)")
    p_init.add_argument(
        "--reset-frozen",
        action="store_true",
        help="이미 동결(freeze)된 보드를 정말로 초기화할 때만 --force와 함께 지정 (사용자 확인 필수)",
    )

    p_patch = sub.add_parser("patch", help="노드 추가/수정, 심문 핀 해소(resolve), 대안 기각(kill)")
    p_patch.add_argument("board_dir", help="보드 폴더 경로")
    p_patch.add_argument("--file", default="-", help="패치 JSON 파일 경로 (기본: '-' stdin)")
    p_patch.add_argument("--summary", help="이번 패치 한 줄 요약")

    p_freeze = sub.add_parser("freeze", help="종료 게이트 검증 후 Spec 동결 (Grill → Execute)")
    p_freeze.add_argument("board_dir", help="보드 폴더 경로")
    p_freeze.add_argument("--version", help="동결할 Spec 버전 (기본: v1.0)")
    p_freeze.add_argument("--reason", help="동결 메모")

    p_prop = sub.add_parser("propose-spec", help="반증 발생 시 동결된 Spec의 변경 제안서 등록")
    p_prop.add_argument("board_dir", help="보드 폴더 경로")
    p_prop.add_argument("--to", dest="to_version", required=True, help="목표 버전 (예: v1.1)")
    p_prop.add_argument("--reason", required=True, help="변경이 필요한 실험적/기술적 근거 요약")
    p_prop.add_argument("--evidence", help="반증 데이터나 로그 경로")
    p_prop.add_argument("--file", default="-", help="변경 내역(changes) JSON 파일 경로 (기본: '-' stdin)")

    p_sign = sub.add_parser("signoff-spec", help="사용자가 승인한 Spec 변경 제안서를 적용하고 새 버전으로 동결")
    p_sign.add_argument("board_dir", help="보드 폴더 경로")
    p_sign.add_argument("--note", help="사용자 승인 메모")

    p_rej = sub.add_parser("reject-spec", help="Spec 변경 제안서를 기각하고 Killed 이력에 기록")
    p_rej.add_argument("board_dir", help="보드 폴더 경로")
    p_rej.add_argument("--reason", required=True, help="기각 사유")

    p_comp = sub.add_parser("complete-h2", help="완료된 H2 마일스톤을 증거(Evidence)로 압축·동결")
    p_comp.add_argument("board_dir", help="보드 폴더 경로")
    p_comp.add_argument("h2_id", help="완료할 H2 노드 ID (예: M1)")
    p_comp.add_argument("--summary", required=True, help="핵심 달성 결과 및 증거 한 줄 요약")
    p_comp.add_argument("--metric", action="append", help="핵심 달성 수치 KEY=VALUE (여러 번 지정 가능)")
    p_comp.add_argument("--artifact", action="append", help="근거 데이터/그림 파일 경로 (여러 번 지정 가능)")
    p_comp.add_argument("--lock-verified", action="store_true", help="이 H2가 검증(verifies)한 To-Be-Tested Spec도 함께 Locked로 확정")
    p_comp.add_argument("--force", action="store_true", help="실패/블록 하위 H3가 있어도 강제 아카이브")

    p_status = sub.add_parser("status", help="보드 상태, 종료 게이트 준비도, Spec 변조 여부 점검")
    p_status.add_argument("board_dir", help="보드 폴더 경로")

    p_exp = sub.add_parser("export", help="SPEC.md와 MILESTONE.md 재렌더링")
    p_exp.add_argument("board_dir", help="보드 폴더 경로")

    p_serve = sub.add_parser("serve", help="실시간 SSE 파일 워처 및 2D 계기판 뷰어 실행")
    p_serve.add_argument("board_dir", help="보드 폴더 경로")
    p_serve.add_argument("--host", default="127.0.0.1", help="바인딩 호스트 (기본: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="포트 (기본: 8765, 0이면 자동 할당)")
    p_serve.add_argument("--open", action="store_true", help="시작 시 기본 브라우저 열기")

    return p


def force_utf8_stdio() -> None:
    """Korean Windows consoles default to cp949; emit UTF-8 so non-cp949 text cannot crash after a write."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (ValueError, OSError):
            pass


def emit_json(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    force_utf8_stdio()
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.cmd == "serve":
            return cmd_serve(args)
        handlers = {
            "init": cmd_init,
            "patch": cmd_patch,
            "freeze": cmd_freeze,
            "propose-spec": cmd_propose_spec,
            "signoff-spec": cmd_signoff_spec,
            "reject-spec": cmd_reject_spec,
            "complete-h2": cmd_complete_h2,
            "status": cmd_status,
            "export": cmd_export,
        }
        result = handlers[args.cmd](args)
        emit_json(result)
        return 0 if result.get("ok", True) else 2
    except BoardError as err:
        out = {
            "ok": False,
            "error_code": err.code,
            "message": err.message,
        }
        if err.details is not None:
            out["details"] = err.details
        emit_json(out)
        return err.exit_code
    except OSError as exc:
        emit_json({"ok": False, "error_code": "IO_ERROR", "message": f"파일 입출력 오류: {exc}"})
        return 1
    except Exception as exc:  # noqa: BLE001 - every failure must keep the JSON envelope
        emit_json({
            "ok": False,
            "error_code": "INTERNAL_ERROR",
            "message": f"예상하지 못한 내부 오류: {type(exc).__name__}: {exc}",
        })
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
