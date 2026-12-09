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

SEALED_FIELDS = ("zone", "kind", "title", "summary", "gate", "body")


class BoardError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 2, details: Any = None):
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


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp_path.write_text(content, encoding="utf-8", newline="\n")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def atomic_write_json(path: Path, data: Any) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, text)


def read_json_input(path_or_dash: str) -> Any:
    if path_or_dash == "-":
        raw = sys.stdin.buffer.read().decode("utf-8-sig")
    else:
        raw = Path(path_or_dash).read_text(encoding="utf-8-sig")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BoardError("INVALID_JSON_INPUT", f"입력 JSON 파싱 실패: {exc}", exit_code=2) from exc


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
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise BoardError("CORRUPT_BOARD_JSON", f"board.json 파싱 오류: {exc}", exit_code=1) from exc


def canonical_node_seal(node: dict[str, Any]) -> dict[str, Any]:
    snap = {k: node.get(k) for k in SEALED_FIELDS}
    if node.get("evidence") is not None:
        snap["evidence"] = node.get("evidence")
    raw = json.dumps(snap, ensure_ascii=False, sort_keys=True)
    return {
        "id": node["id"],
        "hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        "fields": snap,
    }


def build_locked_seal(board: dict[str, Any]) -> dict[str, Any]:
    sealed_nodes: dict[str, Any] = {}
    phase = board.get("phase", "grilling")
    for node in board.get("nodes", []):
        if node.get("zone") == "killed":
            continue
        should_seal = False
        if phase in {"executing", "revising_spec"}:
            if node.get("zone") == "spec" and node.get("epistemic") in {"locked", "to_be_tested"}:
                should_seal = True
            elif node.get("zone") == "milestone" and node.get("kind") == "h2":
                # H2 spine title & gate (and archived evidence) are frozen once Spec freezes
                should_seal = True
        if node.get("exec_status") == "archived":
            should_seal = True
        if should_seal:
            if node.get("zone") == "milestone" and node.get("kind") == "h2" and node.get("exec_status") != "archived":
                # For active/future H2s, body (future memo) may evolve, while title/gate/zone/kind stay sealed!
                h2_fields = {k: node.get(k) for k in ("zone", "kind", "title", "gate")}
                raw = json.dumps(h2_fields, ensure_ascii=False, sort_keys=True)
                sealed_nodes[node["id"]] = {
                    "id": node["id"],
                    "mode": "h2_spine",
                    "hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                    "fields": h2_fields,
                }
            else:
                entry = canonical_node_seal(node)
                entry["mode"] = "full"
                sealed_nodes[node["id"]] = entry
    return {
        "spec_version": board.get("spec_version"),
        "revision": board.get("revision"),
        "sealed_at": now_iso(),
        "nodes": sealed_nodes,
    }


def check_tamper(board_dir: Path, board: dict[str, Any]) -> list[dict[str, Any]]:
    seal_path = board_paths(board_dir)["seal"]
    if not seal_path.exists():
        return []
    try:
        seal = json.loads(seal_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return [{"id": "__seal__", "issue": "locked_seal.json 파일이 손상되었습니다."}]

    sealed_map: dict[str, Any] = seal.get("nodes", {})
    if not sealed_map:
        return []

    current_map = {n["id"]: n for n in board.get("nodes", [])}
    violations: list[dict[str, Any]] = []
    for nid, expected in sealed_map.items():
        cur = current_map.get(nid)
        if cur is None:
            violations.append({
                "id": nid,
                "issue": "동결(Locked) 노드가 삭제되었습니다.",
                "before": expected.get("fields"),
                "after": None,
            })
            continue
        if cur.get("zone") == "killed":
            violations.append({
                "id": nid,
                "issue": "동결(Locked) 노드가 승인 없이 Killed로 이동되었습니다.",
                "before": expected.get("fields"),
                "after": {"zone": "killed"},
            })
            continue
        fields_to_check = tuple(expected.get("fields", {}).keys())
        changed_fields: dict[str, dict[str, Any]] = {}
        for f in fields_to_check:
            before_val = expected["fields"].get(f)
            after_val = cur.get(f)
            if before_val != after_val:
                changed_fields[f] = {"before": before_val, "after": after_val}
        if changed_fields:
            violations.append({
                "id": nid,
                "issue": "동결(Locked) 노드가 승인 절차(signoff-spec) 없이 변조되었습니다.",
                "changed_fields": changed_fields,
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
        "order": int(raw["order"]) if raw.get("order") is not None else (index_fallback + 1) * 10,
        "title": title,
        "summary": str(raw.get("summary") or "").strip(),
        "thread": thread_list,
        "recommendation": clean_opt_str(raw.get("recommendation")),
        "ask": clean_opt_str(raw.get("ask")),
        "gate": clean_opt_str(raw.get("gate")),
        "branch_on_fail": clean_opt_str(raw.get("branch_on_fail")),
        "options": options,
        "evidence": raw.get("evidence"),
        "links": links,
        "body": str(raw.get("body") or "").strip(),
    }
    for extra_key in ("killed_reason", "killed_at_rev", "original_zone"):
        if raw.get(extra_key) is not None:
            node[extra_key] = raw[extra_key]
    return node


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

    # Every spec node marked to_be_tested must be referenced by a milestone verifies/impacts link or anchor
    verified_targets: set[str] = set()
    for m in h2_nodes + h3_nodes:
        for link in m.get("links", []):
            if link.get("kind") in {"verifies", "impacts", "feeds"}:
                verified_targets.add(link["to"])
        if m.get("anchor"):
            verified_targets.add(m["anchor"])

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


def save_board_and_projections(
    board_dir: Path,
    board: dict[str, Any],
    action_type: str,
    action_summary: str,
    update_seal: bool = False,
    archive_spec_version: str | None = None,
) -> list[str]:
    paths = board_paths(board_dir)
    board["nodes"] = sort_nodes(board.get("nodes", []))
    warnings = validate_board_structure(board)

    board["updated_at"] = now_iso()
    board["last_action"] = {
        "type": action_type,
        "summary": action_summary,
        "at": board["updated_at"],
    }

    paths["history"].mkdir(parents=True, exist_ok=True)
    atomic_write_json(paths["board"], board)

    rev = int(board.get("revision", 1))
    snap_name = f"{rev:04d}_{slugify(action_type)}.json"
    atomic_write_json(paths["history"] / snap_name, board)

    if update_seal:
        seal = build_locked_seal(board)
        atomic_write_json(paths["seal"], seal)

    spec_md = render_spec_markdown(board)
    milestone_md = render_milestone_markdown(board)
    atomic_write_text(paths["spec_md"], spec_md)
    atomic_write_text(paths["milestone_md"], milestone_md)

    if archive_spec_version:
        paths["specs_dir"].mkdir(parents=True, exist_ok=True)
        safe_ver = re.sub(r"[^0-9A-Za-z._-]+", "_", archive_spec_version)
        atomic_write_text(paths["specs_dir"] / f"SPEC_{safe_ver}.md", spec_md)

    return warnings


def enforce_patch_lock_rules(
    board_dir: Path,
    board: dict[str, Any],
    existing: dict[str, Any],
    incoming: dict[str, Any],
    allow_unlock: bool = False,
) -> None:
    nid = existing["id"]
    phase = board.get("phase", "grilling")

    # 1. Check cryptographic seal from freeze / complete-h2
    seal_path = board_paths(board_dir)["seal"]
    if seal_path.exists():
        seal = json.loads(seal_path.read_text(encoding="utf-8-sig"))
        sealed_entry = (seal.get("nodes") or {}).get(nid)
        if sealed_entry:
            for field, before_val in (sealed_entry.get("fields") or {}).items():
                if field in incoming and incoming[field] != before_val:
                    raise BoardError(
                        "LOCKED_MUTATION_DENIED",
                        (
                            f"동결된 노드 '{nid}'의 '{field}' 필드는 patch로 직접 수정할 수 없습니다. "
                            "실험 반증이나 요구사항 변경이 생겼다면 `board.py propose-spec`으로 Spec 변경 제안서를 올리고 "
                            "사용자의 승인(`signoff-spec`)을 받으세요."
                        ),
                        exit_code=2,
                        details={"id": nid, "field": field, "before": before_val, "attempted": incoming[field]},
                    )
            if incoming.get("epistemic") and incoming["epistemic"] != existing.get("epistemic"):
                raise BoardError(
                    "LOCKED_MUTATION_DENIED",
                    f"동결된 노드 '{nid}'의 epistemic 상태를 patch로 해제할 수 없습니다 (`propose-spec` 사용).",
                    exit_code=2,
                )

    # 2. In executing/revising_spec phase, adding brand-new Spec nodes or H2 spine nodes directly via patch is also blocked!
    if phase in {"executing", "revising_spec"}:
        new_zone = incoming.get("zone", existing.get("zone"))
        if existing.get("zone") != "spec" and new_zone == "spec":
            raise BoardError(
                "LOCKED_SPEC_ZONE",
                f"동결 이후에는 patch로 노드를 Spec 구역으로 옮길 수 없습니다 (`propose-spec` 사용): {nid}",
                exit_code=2,
            )

    # 3. Even during grilling, if a node was already marked locked by user feedback, don't silently alter its core spec without unlock_reason
    if phase == "grilling" and existing.get("epistemic") == "locked" and not allow_unlock:
        for field in ("title", "summary", "gate", "zone"):
            if field in incoming and incoming[field] != existing.get(field):
                raise BoardError(
                    "GRILL_LOCKED_NODE",
                    (
                        f"이미 확정(locked)된 노드 '{nid}'의 '{field}'를 바꾸려면 패치 항목에 "
                        "\"unlock_reason\": \"사용자 지시 요약\"을 명시해야 합니다."
                    ),
                    exit_code=2,
                )


def merge_node_patch(existing: dict[str, Any], patch_item: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(existing)
    for k, v in patch_item.items():
        if k == "unlock_reason":
            continue
        merged[k] = v
    return normalize_and_validate_node(merged, index_fallback=merged.get("order", 10) // 10)


def cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    paths = board_paths(board_dir)
    if paths["board"].exists() and not args.force:
        raise BoardError(
            "BOARD_ALREADY_EXISTS",
            f"이미 board.json이 존재합니다: {paths['board']} (덮어쓰려면 --force)",
            exit_code=2,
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
        for idx, item in enumerate(raw_nodes):
            initial_nodes.append(normalize_and_validate_node(item, index_fallback=idx))

    if domain not in VALID_DOMAINS:
        raise BoardError("INVALID_DOMAIN", f"유효하지 않은 domain={domain!r}")

    if args.force and paths["seal"].exists():
        paths["seal"].unlink()

    board: dict[str, Any] = {
        "schema_version": "1.0",
        "title": title,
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
        "warnings": warnings,
    }


def apply_kill_to_node(board_dir: Path, board: dict[str, Any], target: dict[str, Any], reason: str, rev: int) -> None:
    # Block killing sealed locked nodes directly
    seal_path = board_paths(board_dir)["seal"]
    if seal_path.exists():
        seal = json.loads(seal_path.read_text(encoding="utf-8-sig"))
        if target["id"] in (seal.get("nodes") or {}):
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
    if not isinstance(payload, dict):
        raise BoardError("INVALID_PATCH", "패치 입력은 JSON 객체여야 합니다 (`upsert`, `resolve`, `kill`).")

    next_rev = int(board.get("revision", 1)) + 1
    phase = board.get("phase", "grilling")
    node_map: dict[str, dict[str, Any]] = {n["id"]: n for n in board.get("nodes", [])}
    touched: list[str] = []

    if payload.get("title"):
        board["title"] = str(payload["title"]).strip()

    # 1. Process `upsert`
    for idx, item in enumerate(payload.get("upsert") or []):
        if not isinstance(item, dict) or not item.get("id"):
            raise BoardError("INVALID_UPSERT_ITEM", "upsert 항목마다 id가 필요합니다.")
        nid = str(item["id"]).strip()
        if nid in node_map:
            existing = node_map[nid]
            enforce_patch_lock_rules(
                board_dir,
                board,
                existing,
                item,
                allow_unlock=bool(item.get("unlock_reason")),
            )
            node_map[nid] = merge_node_patch(existing, item)
        else:
            if phase in {"executing", "revising_spec"} and item.get("zone") == "spec":
                raise BoardError(
                    "LOCKED_SPEC_ADD_DENIED",
                    f"Spec이 동결된 상태({phase})에서는 새 Spec 노드 '{nid}'를 patch로 바로 추가할 수 없습니다 (`propose-spec` 사용).",
                    exit_code=2,
                )
            node_map[nid] = normalize_and_validate_node(item, index_fallback=len(node_map) + idx)
        touched.append(nid)

    # 2. Process `resolve` (convenience macro for resolving Grill Pins / Assumptions!)
    for res in payload.get("resolve") or []:
        if not isinstance(res, dict) or not res.get("id") or not res.get("action"):
            raise BoardError("INVALID_RESOLVE_ITEM", "resolve 항목에는 id와 action(lock|test|kill|answer)이 필요합니다.")
        rid = str(res["id"]).strip()
        action = str(res["action"]).strip()
        note = str(res.get("note", "")).strip()
        choice = str(res.get("choice", "")).strip()
        if rid not in node_map:
            raise BoardError("NODE_NOT_FOUND", f"resolve 대상 노드가 없습니다: {rid}")
        target = node_map[rid]

        # Optional secondary updates triggered by choosing an option
        for sub_patch in res.get("apply_to") or []:
            sid = str(sub_patch.get("id", "")).strip()
            if sid in node_map:
                enforce_patch_lock_rules(
                    board_dir,
                    board,
                    node_map[sid],
                    sub_patch,
                    allow_unlock=True,
                )
                node_map[sid] = merge_node_patch(node_map[sid], sub_patch)
            else:
                node_map[sid] = normalize_and_validate_node(sub_patch, index_fallback=len(node_map))
            touched.append(sid)

        # Optional creation of an H3 verification task when promoting to To-Be-Tested
        created_h3_id: str | None = None
        if res.get("create_h3"):
            h3_raw = dict(res["create_h3"])
            h3_raw.setdefault("zone", "milestone")
            h3_raw.setdefault("kind", "h3")
            h3_raw.setdefault("epistemic", "to_be_tested")
            h3_raw.setdefault("exec_status", "pending")
            links = list(h3_raw.get("links") or [])
            anchor_target = target.get("anchor") or (rid if target.get("zone") != "grill" else None)
            if anchor_target and not any(
                (isinstance(l, dict) and l.get("to") == anchor_target) for l in links
            ):
                links.append({"to": anchor_target, "kind": "verifies"})
            h3_raw["links"] = links
            h3_node = normalize_and_validate_node(h3_raw, index_fallback=len(node_map))
            node_map[h3_node["id"]] = h3_node
            created_h3_id = h3_node["id"]
            touched.append(created_h3_id)

        if action == "lock":
            if target.get("zone") == "grill":
                reason_str = f"결정 완료{f' (선택: {choice})' if choice else ''}{f': {note}' if note else ''}"
                apply_kill_to_node(board_dir, board, target, reason_str, next_rev)
            else:
                target["epistemic"] = "locked"
                if note:
                    target["body"] = (target.get("body", "") + f"\n\n- **확정 메모**: {note}").strip()
        elif action == "answer":
            reason_str = f"심문 응답 반영{f' (선택: {choice})' if choice else ''}{f': {note}' if note else ''}"
            apply_kill_to_node(board_dir, board, target, reason_str, next_rev)
        elif action == "test":
            if target.get("zone") == "grill":
                anchor_id = target.get("anchor")
                if anchor_id and anchor_id in node_map and node_map[anchor_id].get("epistemic") == "assumption":
                    node_map[anchor_id]["epistemic"] = "to_be_tested"
                    touched.append(anchor_id)
                reason_str = f"실험/검증 태스크로 승격{f' ({created_h3_id})' if created_h3_id else ''}{f': {note}' if note else ''}"
                apply_kill_to_node(board_dir, board, target, reason_str, next_rev)
            else:
                target["epistemic"] = "to_be_tested"
                if created_h3_id and not any(l["to"] == target["id"] for l in node_map[created_h3_id]["links"]):
                    node_map[created_h3_id]["links"].append({"to": target["id"], "kind": "verifies"})
        elif action == "kill":
            apply_kill_to_node(board_dir, board, target, note or "사용자 피드백으로 기각", next_rev)
        else:
            raise BoardError("INVALID_RESOLVE_ACTION", f"알 수 없는 resolve action={action!r} (lock|test|kill|answer)")
        touched.append(rid)

    # 3. Process `kill`
    for kitem in payload.get("kill") or []:
        if isinstance(kitem, str):
            kid, kreason, hard = kitem.strip(), "기각됨", False
        elif isinstance(kitem, dict) and kitem.get("id"):
            kid = str(kitem["id"]).strip()
            kreason = str(kitem.get("reason", "기각됨")).strip()
            hard = bool(kitem.get("hard_delete", False))
        else:
            raise BoardError("INVALID_KILL_ITEM", "kill 항목은 노드 ID 문자열 또는 {id, reason} 객체여야 합니다.")
        if kid not in node_map:
            raise BoardError("NODE_NOT_FOUND", f"kill 대상 노드가 없습니다: {kid}")
        if hard and phase == "grilling":
            del node_map[kid]
        else:
            apply_kill_to_node(board_dir, board, node_map[kid], kreason, next_rev)
        touched.append(kid)

    board["nodes"] = list(node_map.values())
    board["revision"] = next_rev
    summary = args.summary or payload.get("summary") or f"노드 패치 ({len(set(touched))}개)"
    warnings = save_board_and_projections(board_dir, board, "patch", summary)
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
    board = load_board(board_dir)
    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "동결 전 변조된 Locked 노드가 감지되었습니다.", details=tamper)

    readiness = evaluate_freeze_readiness(board)
    if not readiness["ready"]:
        raise BoardError(
            "FREEZE_GATE_BLOCKED",
            "종료 게이트(Freeze Gate) 조건을 만족하지 못해 Spec을 동결할 수 없습니다:\n- "
            + "\n- ".join(readiness["blockers"]),
            exit_code=2,
            details=readiness,
        )

    version = args.version or ("v1.0" if board.get("spec_version", "").endswith("draft") else board["spec_version"])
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


def cmd_propose_spec(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    board = load_board(board_dir)
    if board.get("phase") == "grilling":
        raise BoardError(
            "NOT_FROZEN_YET",
            "아직 초기 심문(grilling) 단계이므로 propose-spec 대신 `patch`로 바로 수정한 뒤 `freeze`하세요.",
            exit_code=2,
        )
    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "변조된 Locked 노드가 감지되었습니다.", details=tamper)

    payload = read_json_input(args.file)
    if not isinstance(payload, dict) or not payload.get("changes"):
        raise BoardError("INVALID_PROPOSAL", "제안서 JSON에는 최소 1개 이상의 `changes` 배열이 필요합니다.")

    node_map = {n["id"]: n for n in board.get("nodes", [])}
    normalized_changes: list[dict[str, Any]] = []
    impacted: set[str] = set(str(x).strip() for x in (payload.get("impacted_nodes") or []) if str(x).strip())

    for ch in payload["changes"]:
        op = ch.get("op")
        tid = str(ch.get("target_id", "")).strip()
        if op not in {"update", "add", "kill"} or not tid:
            raise BoardError("INVALID_PROPOSAL_CHANGE", "각 change 항목은 op(update|add|kill)와 target_id가 필요합니다.")
        before_snap = copy.deepcopy(node_map[tid]) if tid in node_map else None
        if op in {"update", "kill"} and before_snap is None:
            raise BoardError("PROPOSAL_TARGET_NOT_FOUND", f"변경 대상 노드가 보드에 없습니다: {tid}")
        if op == "add" and before_snap is not None:
            raise BoardError("PROPOSAL_TARGET_EXISTS", f"추가하려는 노드 ID가 이미 존재합니다: {tid}")
        normalized_changes.append({
            "op": op,
            "target_id": tid,
            "patch": ch.get("patch") or {},
            "reason": ch.get("reason") or "",
            "before": {k: before_snap.get(k) for k in ("title", "summary", "gate", "body")} if before_snap else None,
        })
        impacted.add(tid)

    from_ver = board.get("spec_version", "v1.0")
    to_ver = args.to_version
    prop_id = f"P{int(board.get('revision', 1)) + 1}"
    proposal = {
        "id": prop_id,
        "from_version": from_ver,
        "to_version": to_ver,
        "reason": args.reason,
        "evidence_ref": args.evidence or payload.get("evidence_ref") or "",
        "impacted_nodes": sorted(impacted),
        "changes": normalized_changes,
        "created_at": now_iso(),
    }

    # Remove any previous auto-generated proposal pin card before adding the new one
    board["nodes"] = [
        n for n in board.get("nodes", []) if not (n.get("zone") == "grill" and n.get("kind") == "proposal")
    ]
    first_anchor = normalized_changes[0]["target_id"] if normalized_changes[0]["target_id"] in node_map else None
    change_lines = []
    for ch in normalized_changes:
        p = ch.get("patch") or {}
        preview = p.get("summary") or p.get("gate") or p.get("title") or ch["op"]
        change_lines.append(f"- **`{ch['target_id']}` ({ch['op']})**: {preview}")

    prop_card = normalize_and_validate_node({
        "id": prop_id,
        "zone": "grill",
        "kind": "proposal",
        "epistemic": "grill",
        "anchor": first_anchor,
        "title": f"Spec 변경 제안 ({from_ver} → {to_ver})",
        "summary": args.reason,
        "thread": [
            args.reason,
            f"근거 데이터: {proposal['evidence_ref'] or '명시되지 않음'}",
            "바뀌는 항목:\n" + "\n".join(change_lines),
        ],
        "recommendation": f"반증 데이터가 확인되었으므로 {to_version_label(to_ver)}로 개정 후 영향받는 마일스톤({', '.join(sorted(impacted))}) 기준으로 이어가는 것을 추천합니다.",
        "ask": "이 변경안대로 승인할까요, 아니면 수치를 다르게 조정하거나 기존 스펙을 유지할까요?",
        "links": [{"to": nid, "kind": "impacts"} for nid in sorted(impacted) if nid in node_map],
        "body": (
            f"### 변경 사유\n{args.reason}\n\n"
            f"### 근거 데이터\n{proposal['evidence_ref'] or '명시되지 않음'}\n\n"
            f"### 제안 변경 내역\n" + "\n".join(change_lines)
        ),
    })
    board["nodes"].append(prop_card)

    # Also allow optional extra Grill Pins inside proposal payload
    for g_raw in payload.get("grill_pins") or []:
        g_raw.setdefault("zone", "grill")
        g_raw.setdefault("kind", "grill_pin")
        board["nodes"].append(normalize_and_validate_node(g_raw))

    board["active_proposal"] = proposal
    board["phase"] = "revising_spec"
    board["revision"] = int(board.get("revision", 1)) + 1

    warnings = save_board_and_projections(
        board_dir,
        board,
        f"propose_{to_ver}",
        f"Spec 변경 제안 ({from_ver} → {to_ver}): {args.reason}",
    )
    return {
        "ok": True,
        "action": "propose-spec",
        "proposal_id": prop_id,
        "revision": board["revision"],
        "phase": board["phase"],
        "from_version": from_ver,
        "to_version": to_ver,
        "warnings": warnings,
    }


def to_version_label(ver: str) -> str:
    return ver if ver.startswith("v") else f"v{ver}"


def cmd_signoff_spec(args: argparse.Namespace) -> dict[str, Any]:
    board_dir = Path(args.board_dir).resolve()
    board = load_board(board_dir)
    proposal = board.get("active_proposal")
    if not proposal:
        raise BoardError("NO_ACTIVE_PROPOSAL", "승인할 활성 Spec 변경 제안서(active_proposal)가 없습니다.", exit_code=2)

    tamper = check_tamper(board_dir, board)
    if tamper:
        raise BoardError("SPEC_MUTATION_DETECTED", "승인 전 변조된 Locked 노드가 감지되었습니다.", details=tamper)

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

    for ch in proposal.get("changes", []):
        op = ch["op"]
        tid = ch["target_id"]
        patch_data = dict(ch.get("patch") or {})
        if op == "update":
            merged = merge_node_patch(node_map[tid], patch_data)
            if merged["zone"] == "spec" and merged["epistemic"] != "to_be_tested":
                merged["epistemic"] = "locked"
            node_map[tid] = merged
        elif op == "add":
            patch_data["id"] = tid
            patch_data.setdefault("zone", "spec")
            patch_data.setdefault("epistemic", "locked")
            node_map[tid] = normalize_and_validate_node(patch_data, index_fallback=len(node_map))
        elif op == "kill":
            target = node_map[tid]
            target["original_zone"] = target.get("zone")
            target["zone"] = "killed"
            target["kind"] = "killed"
            target["killed_reason"] = f"Spec {proposal['to_version']} 개정 승인으로 폐기: {proposal['reason']}"
            target["killed_at_rev"] = next_rev

    to_ver = proposal["to_version"]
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

    next_rev = int(board.get("revision", 1)) + 1
    prop_id = proposal["id"]
    for n in board.get("nodes", []):
        if n["id"] == prop_id or (n.get("zone") == "grill" and n.get("kind") == "proposal"):
            n["original_zone"] = "grill"
            n["zone"] = "killed"
            n["kind"] = "killed"
            n["killed_reason"] = f"Spec 변경 제안({proposal['from_version']}→{proposal['to_version']}) 기각: {args.reason}"
            n["killed_at_rev"] = next_rev

    board["active_proposal"] = None
    board["phase"] = "executing"
    board["revision"] = next_rev

    warnings = save_board_and_projections(
        board_dir,
        board,
        f"reject_{prop_id}",
        f"Spec 변경 제안 기각: {args.reason}",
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
        raise BoardError("SPEC_MUTATION_DETECTED", "변조된 Locked 노드가 감지되었습니다.", details=tamper)

    h2_id = args.h2_id.strip()
    node_map = {n["id"]: n for n in board.get("nodes", [])}
    if h2_id not in node_map:
        raise BoardError("NODE_NOT_FOUND", f"H2 노드를 찾을 수 없습니다: {h2_id}")
    h2 = node_map[h2_id]
    if h2.get("zone") != "milestone" or h2.get("kind") != "h2":
        raise BoardError("NOT_H2_NODE", f"노드 '{h2_id}'는 Milestone H2 노드가 아닙니다.")

    children = [n for n in board.get("nodes", []) if n.get("parent") == h2_id and n.get("zone") == "milestone"]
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
        for vid in verified_ids:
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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="board.py",
        description="grill-board: 2D 심문 보드 및 살아 있는 마일스톤 SSOT 게이트키퍼 CLI",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="새 보드 폴더 초기화")
    p_init.add_argument("board_dir", help="보드 데이터를 저장할 폴더 경로")
    p_init.add_argument("--title", default="새 연구/개발 보드", help="프로젝트/연구 제목")
    p_init.add_argument("--domain", default="research", choices=sorted(VALID_DOMAINS))
    p_init.add_argument("--from-json", help="초기 노드 JSON 파일 경로 ('-'면 stdin)")
    p_init.add_argument("--force", action="store_true", help="기존 board.json 덮어쓰기")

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


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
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
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0 if result.get("ok", True) else 2
    except BoardError as err:
        out = {
            "ok": False,
            "error_code": err.code,
            "message": err.message,
        }
        if err.details is not None:
            out["details"] = err.details
        sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        return err.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
