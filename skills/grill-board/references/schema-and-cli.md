# 스키마 및 CLI 레퍼런스

## 1. 폴더 구조 (`<보드 폴더>/`)

```
<보드 폴더>/
  board.json                  단일 진실 원천(SSOT). board.py를 통해서만 원자적 갱신
  SPEC.md                     현재 Spec의 자동 투영 마크다운 (하위 에이전트·Git 열람용)
  MILESTONE.md                현재 Living Milestone 및 증거 아카이브의 자동 투영 마크다운
  specs/
    SPEC_v1.0.md              동결·승인된 각 버전별 불변 스펙 아카이브
  .board_history/
    0001_init.json            턴 단위 자동 스냅샷 (타임라인 및 Semantic Diff 기준)
    locked_seal.json          동결된 Spec·H2 검증 게이트·완료 증거·대기 중인 변경 제안의 SHA-256 봉인
    _reset_<시각>/            init --force 때 옮겨 둔 이전 보드의 스냅샷·Spec 아카이브
```

## 2. 2D 흐름도 열 배치 규칙 (`zone` + `kind`)

뷰어는 픽셀 좌표(`x`, `y`) 없이 노드의 의미 역할과 의존성(`depends_on`)만으로 **좌 → 우 인과 흐름도**를 자동 배치한다.

| 화면 위치 | `zone` | `kind` | ID 관례 | 겉면 작성 규칙 |
|---|---|---|---|---|
| **좌측 열 (전제·경계)** | `spec` | `invariant`, `context` | `S1`…, `A1`… | 제목 + 쉬운 1줄 요약(35자 안팎). 수식은 `body`로 |
| **중앙 흐름 (단계 1…N)** | `milestone` | `h2` (하위 `h3`) | `M1`… (`M1.1`…) | `M2`에 `depends_on -> M1` 연결. 겉면은 쉬운 1줄, 조건식은 `gate`로 |
| **우측 열 (목표·산출물)** | `spec` | `target`, `deliverable` | `S2`…, `D1`… | 최종 달성 기준·산출물 제목 + 쉬운 1줄. 마일스톤에서 `verifies`/`feeds` 연결 |
| **노드 위 빨간 말풍선** | `grill` | `grill_pin`, `proposal` | `G1`…, `P1`… | `anchor`로 대상 노드에 부착. `thread`(짧은 호흡) + `recommendation` + `ask` 필수 |
| **좌하단 이력 독** | `killed` | `killed` | 원래 ID 유지 | 기각된 대안·해소된 말풍선 (`killed_reason` 보존) |

## 3. 노드 객체 스키마

### 일반 다이어그램 노드 (`spec`, `milestone`)
```json
{
  "id": "M2",
  "zone": "milestone",
  "kind": "h2",
  "epistemic": "locked",
  "exec_status": "pending",
  "parent": null,
  "order": 20,
  "title": "3종 채널 형상 비교 해석",
  "summary": "직선·서펜타인·핀-핀 중 열·압력 균형이 가장 좋은 1종 선정",
  "gate": "9케이스 에너지 오차 <= 1.0% 및 Fig.2~3 비교 데이터 완비",
  "links": [
    {"to": "M1", "kind": "depends_on"},
    {"to": "D1", "kind": "feeds"}
  ],
  "body": "클릭 시 우측 서랍에 표시될 상세 수식·테이블·메모"
}
```

- `order`는 숫자여야 한다. `links`와 `options`는 배열이어야 한다.
- 동결 뒤 봉인된 노드에 `resolve`의 `note`를 남기면 `body` 대신 봉인 밖 필드인 `resolution_note`에 기록된다.

### 완료 증거 (`evidence`)

`complete-h2`가 채우며, patch로 넣을 때도 같은 형식으로 검사·정규화된다. 문자열 하나만 주면 `summary`로 들어간다.

```json
{
  "summary": "기준 해 검증 통과",
  "metrics": {"rel_err": "0.72%", "runtime_s": 18},
  "artifacts": ["results/m1.json"]
}
```

### 빨간 질문 말풍선 노드 (`grill_pin`)
```json
{
  "id": "G1",
  "zone": "grill",
  "kind": "grill_pin",
  "epistemic": "grill",
  "anchor": "M2",
  "order": 10,
  "title": "채널 3종을 다 최적화할까, 1등만 골라 집중할까?",
  "thread": [
    "3종을 전부 파라미터 최적화까지 돌리면 케이스가 130개가 넘어가서 계산만 닷새가 걸려.",
    "반대로 처음부터 1종만 찍어서 가면 리뷰어가 '왜 서펜타인은 안 해봤냐'고 태클 걸 확률이 높고."
  ],
  "recommendation": "M2에서는 기본 치수로 3종을 빠르게 비교해 물리적 우열만 증명하고, M3 최적화는 1등 형상 하나에만 집중하는 2단 전략을 추천해. 계산 시간은 절반(70시간)으로 줄면서 리뷰어 방어용 비교 그림(Fig.3)까지 챙길 수 있거든.",
  "ask": "이 2단 전략으로 갈까, 아니면 처음부터 집중하고 싶은 특정 형상이 있어?",
  "links": [{"to": "D1", "kind": "impacts"}]
}
```

### Spec 변경 제안서 (`propose-spec --file`)

```json
{
  "changes": [
    {"op": "update", "target_id": "S2", "patch": {"gate": "rel_rmse <= 0.025"}, "reason": "실측 센서 불확도 반영"},
    {"op": "add", "target_id": "M4", "patch": {"zone": "milestone", "kind": "h2", "title": "...", "summary": "...", "gate": "..."}},
    {"op": "kill", "target_id": "D2", "reason": "범위 축소"}
  ],
  "impacted_nodes": ["M2"],
  "grill_pins": []
}
```

- `op`: `update`(기존 노드 수정), `add`(새 Spec·H2 노드 추가, `zone` 기본값 `spec`), `kill`(기각 이력으로 이동). 한 제안서에서 같은 노드는 한 번만 바꿀 수 있다.
- 등록되면 `board.json`의 `active_proposal`에 `{id, from_version, to_version, reason, evidence_ref, impacted_nodes, changes, created_at, content_sha256}`가 기록된다. 각 change에는 적용 전후 값(`before`, `after`)과 화면용 한 줄 요약(`lines`, 예: `S2.gate: rel_rmse <= 0.02 → rel_rmse <= 0.025`)이 붙는다.
- 제안 말풍선(`P#`)은 이 변경 내역에서 자동으로 만들어지며, 제안서와 말풍선 모두 patch로 고칠 수 없다. `signoff-spec`은 `content_sha256`과 대상 노드의 현재 값을 다시 확인한 뒤 그대로 적용하고 새 버전으로 봉인한다.

## 4. 주요 CLI 명령 요약

모든 명령은 JSON을 표준 출력(UTF-8)으로 반환한다. 실패하면 `{"ok": false, "error_code": ..., "message": ..., "details": ...}`를 출력한다.

| 종료 코드 | 뜻 | 대표 `error_code` |
|---|---|---|
| `0` | 성공 | |
| `1` | 입력·런타임 오류 | `INVALID_JSON_INPUT`, `INPUT_READ_FAILED`, `INVALID_ARGUMENTS`, `NODE_NOT_FOUND`, `INVALID_ORDER`, `INVALID_EVIDENCE`, `INVALID_CREATE_H3`, `INVALID_VERSION`, `IO_ERROR`, `INTERNAL_ERROR` |
| `2` | 봉인·잠금·게이트·단계 위반 | `SPEC_MUTATION_DETECTED`, `LOCKED_MUTATION_DENIED`, `LOCKED_SPEC_ADD_DENIED`, `LOCKED_H2_ADD_DENIED`, `FREEZE_GATE_BLOCKED`, `FREEZE_PHASE_DENIED`, `SPEC_VERSION_EXISTS`, `H2_ALREADY_ARCHIVED`, `H2_OPEN_GRILLS`, `PROPOSAL_CARD_LOCKED`, `PROPOSAL_HASH_MISMATCH`, `PROPOSAL_STALE`, `INIT_FROZEN_BOARD` |

`status`와 뷰어가 보여 주는 변조 항목(`tamper_violations`)에는 `code`가 붙는다: `SEAL_MISSING`, `SEAL_CORRUPT`, `SEAL_UNREADABLE`, `SEAL_HASH_MISMATCH`, `LOCKED_NODE_MUTATED`, `LOCKED_NODE_KILLED`, `UNSEALED_NODE`, `PROPOSAL_TAMPERED` 등.

```bash
# 1. 초기화 및 실시간 뷰어 실행
python scripts/board.py init .grill-board --title "<제목>" --domain research --from-json init.json
python scripts/board.py serve .grill-board --port 8765

# 보드를 처음부터 다시 만들기 (이전 이력은 .board_history/_reset_<시각>/로 백업)
# 이미 동결된 보드는 --reset-frozen까지 줘야 한다
python scripts/board.py init .grill-board --force --from-json init.json

# 2. 사용자의 직접 답변 반영 패치 (upsert / resolve / kill)
python scripts/board.py patch .grill-board --file patch.json --summary "1차 답변 반영"

# 3. 종료 게이트 검증 후 동결 (grilling 단계에서만, 버전 번호 재사용 불가)
python scripts/board.py freeze .grill-board --version v1.0 --reason "심문 완료"

# 4. 완료된 H2를 증거로 압축 (H2마다 한 번, 열린 말풍선이 없어야 함)
python scripts/board.py complete-h2 .grill-board M1 --summary "기준 해 검증 완료" --metric "GCI=0.8%" --lock-verified

# 5. 반증 발생 시 Spec 변경 제안 및 승인/기각
python scripts/board.py propose-spec .grill-board --to v1.1 --reason "반증 사유" --evidence "data.csv" --file proposal.json
python scripts/board.py signoff-spec .grill-board --note "승인 메모"
python scripts/board.py reject-spec .grill-board --reason "기각 사유"
```

## 5. 실시간 뷰어 서버 (`serve`)

```bash
python scripts/board.py serve .grill-board --port 8765 [--host 127.0.0.1] [--open]
```

- 시작하면 첫 줄에 `{"ok": true, "url": "http://127.0.0.1:8765/", "port": 8765, "board_dir": "..."}`를 출력한다. 요청한 포트가 쓰이고 있으면 빈 포트로 자동 전환하고 `requested_port`, `note`를 덧붙인다. 사용자에게는 항상 출력된 `url`을 안내한다.
- 기본(루프백) 바인딩에서는 `Host` 헤더가 `127.0.0.1`·`localhost`·`[::1]`과 바인딩 포트일 때만 응답한다(DNS rebinding 차단, 그 밖에는 403 `FORBIDDEN_HOST`).
- `--host 0.0.0.0`이나 LAN IP로 띄우면(모바일 열람 등) 실행마다 무작위 토큰이 생긴다. 출력된 `url`에 `?token=...`이 붙고 `token_required: true`가 표시된다. 그 주소로 한 번 열면 쿠키가 설정되고, 토큰 없이 접근하면 403 `TOKEN_REQUIRED`다.
- `/api/state?rev=N`에 없는 리비전을 주면 404 `REV_NOT_FOUND`를 돌려준다.
