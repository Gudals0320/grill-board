---
name: grill-board
description: 공학 연구나 소프트웨어 개발의 초기 스펙 심문(2D grill-me)부터 Spec 동결(Freeze), 롤링 마일스톤(Living Milestone) 개정, 완료 H2 증거(Evidence) 압축, 실험 반증 시 Spec 버전업(v1.x → v1.y) 제안·승인까지 전 주기를 2D 흐름도와 빨간 질문 말풍선 보드로 운영할 때 쓴다. 채팅으로만 길게 문답하는 대신 AI가 전체 인과 흐름도(전제→단계→목표/산출물)를 먼저 그리고, 결정이 필요한 지점마다 짧은 호흡의 맥락·추천 방향과 이유가 담긴 말풍선을 띄워 사용자가 직접 답변을 적어 패치하게 한다. "스펙 보드 만들어줘", "grill-board로 기획 잡자", "2D로 심문해줘", "연구 마일스톤·스펙 정리", "H2 완료 증거 동결", "스펙 버전업 제안" 같은 요청에 쓴다. 한두 줄짜리 단순 버그 수정이나 일회성 질문에는 쓰지 않는다.
---

# grill-board: 2D 흐름도 심문 보드와 살아 있는 마일스톤

채팅으로만 질문 열 개를 주고받으면 사람은 전체 구조를 놓치고, 반대로 빽빽한 글자 박스를 두 줄로 세워 놓으면 아무도 읽지 못한다. 이 스킬은 **불변의 정답지(Frozen Spec)**와 **가변의 실행 경로(Living Milestone)**를 **한눈에 읽히는 좌→우 2D 흐름도(`전제·제약 ──▶ M1 ──▶ M2 ──▶ M3 ──▶ 목표·산출물`)**로 펼치고, 의심스러운 구멍에만 **빨간 질문 말풍선**을 띄워 사용자와 빠르게 합의·검증하는 전 주기 루프를 제공한다.

아래 `scripts/`, `assets/`, `references/` 경로는 모두 이 `SKILL.md`가 있는 `<스킬 폴더>` 기준이다.

## 핵심 원칙 5가지

1. **화면 전체는 '2D 흐름도', 일반 노드는 '쉬운 1줄'로 그린다.**
   - 좌측에는 `전제·경계`(`invariant`, `context`), 중앙에는 가로로 흐르는 `실행 단계`(`M1 ──▶ M2 ──▶ M3` 및 하위 활성 `H3`), 우측에는 `목표·최종 산출물`(`target`, `deliverable`)이 화살표(`depends_on`, `verifies`, `feeds`)로 이어진다.
   - 일반 다이어그램 노드의 겉면(`title`, `summary`)에는 암호 같은 수식이나 긴 전문용어 나열을 절대 쓰지 않는다. **처음 보는 사람도 3초 만에 읽히는 쉬운 말 1줄(30~40자 안팎)**만 적고, 정밀한 수식·`gate` 조건식·표는 클릭 서랍용 `gate`와 `body`에 넣는다.
   - 이미 확정된(`locked`) 노드는 같은 크기를 유지한 채 색·대비만 은은하게 낮아지므로 전체 지도 모양이 한눈에 들어온다.

2. **질문 말풍선(`grill_pin`)은 '스레드(Threads) SNS 식 짧은 호흡 + 구체적 추천과 이유'로 쓴다.**
   - 단순 1줄 포스트잇으로 쓰면 맥락이 없어 답할 수 없고, 5줄짜리 논문 줄글로 쓰면 눈이 튕겨 나간다.
   - 각 질문 말풍선은 아래 3단 호흡으로 끊어 친다:
     1. **`thread` (짧은 호흡 맥락 2~3단락)**: 한 단락에 1~2문장씩 끊어서 *"지금 어떤 상황/문제인지"*, *"어떤 갈림길과 트레이드오프가 있는지"*를 대화하듯 쉽게 푼다.
     2. **`recommendation` (추천 방향과 왜 좋은지)**: 객관식 버튼을 던지고 떠넘기지 말고, **"어떤 방향을 추천하는지, 왜 그게 지금 가장 합리적인지"**를 구체적 근거와 함께 제시한다.
     3. **`ask` (열린 질문 한 문장)**: 사용자가 자기 생각을 바로 적을 수 있게 묻는 짧은 마무리 질문.

3. **프롬프트(답변)는 사용자가 말풍선 안에 직접 쓴다.**
   - 객관식 A/B 선택지 클릭으로 퉁치지 않는다. 사용자가 보드의 각 질문 말풍선 입력창에 자기 말로 직접 답변을 적으면, 뷰어의 프롬프트 조합기가 **`[질문 맥락 + 사용자의 직접 답변]`**을 이어 붙여 채팅으로 넘겨준다. 사용자의 날것 문장 속에 담긴 미묘한 조건과 의도를 빠짐없이 읽고 패치한다.

4. **말로 못 정하는 모호함은 실험(`to_be_tested`)으로 승격한다.**
   - 공학 연구에는 시작 시점에 사람도 답을 모르는 가설이 있다. 억지로 말로 확정하려 들지 말고 해당 가정을 `to_be_tested`(파랑)로 전환한 뒤 이를 판별할 앞선 H3 실험/시뮬레이션 태스크(`verifies` 링크)를 붙인다.

5. **동결된 Spec과 H2 검증 게이트는 절대 임의로 고치지 않는다 (Patch-only & Seal).**
   - `board.json`을 직접 편집하거나 통째로 새로 쓰지 않고 반드시 `python <스킬 폴더>/scripts/board.py` 명령만 쓴다.
   - `freeze` 이후에는 모든 Spec 노드와 H2 제목·검증 게이트(완료한 H2는 증거까지)가 SHA-256 해시(`locked_seal.json`)로 봉인된다. 봉인 파일이 사라지거나, 해시가 맞지 않거나, 봉인 밖의 Spec·H2 노드가 생겨도 변조로 잡힌다.
   - 반증이 나오면 몰래 수치를 낮추지 말고 `propose-spec`으로 변경 제안 말풍선을 올려 사용자의 승인을 받는다. 동결 뒤에 새 Spec·H2 노드를 넣을 때도 `propose-spec`만 쓴다.

---

## 질문 말풍선(`grill_pin`) 작성 예시 (필독)

- **나쁜 예 1 (맥락 없는 한 줄 포스트잇):**
  > `허용 복원 오차 2% vs 3% 선택 필요` → 왜 갈리는지 맥락이 없어 답할 수 없음.
- **나쁜 예 2 (숨 막히는 줄글):**
  > `열전대 고유 불확도가 약 1.5% 존재하는 상황에서 S2 복원 상대 RMSE 목표를 2.0%로 고정할 경우 M2 정규화 파라미터 튜닝 비용이 상승하며 3.0% 완화 시 D1 기여도가 약화되므로 선택 바랍니다.` → 읽히지 않음.
- **좋은 예 (스레드식 짧은 호흡 + 추천 이유):**
  ```json
  {
    "id": "G1",
    "zone": "grill",
    "kind": "grill_pin",
    "anchor": "S2",
    "title": "목표 오차 2%, 실측 노이즈까지 감안하면 너무 빡빡하지 않을까?",
    "thread": [
      "지금 쓰려는 열전대 센서 자체가 이미 1.5%쯤 흔들려.",
      "여기서 전체 목표 오차를 2.0% 하나로 못 박으면, 실제 실험 데이터 맞출 때 센서 노이즈까지 억지로 피팅하다가 과적합이 날 수 있어.",
      "그렇다고 기준을 통째로 3.0%로 풀면 기존 논문 대비 정확도 우위를 주장하기가 애매해지고."
    ],
    "recommendation": "합성 데이터 벤치마크는 2.0%로 빡세게 증명하고, 실측 실험 검증만 센서 불확도를 반영해 3.0%로 이원화하는 걸 추천해. 과적합도 피하고 리뷰어 방어 논리도 제일 단단해져.",
    "ask": "이렇게 합성/실측 기준을 나눌까, 아니면 네가 생각하는 다른 기준선이 있어?"
  }
  ```

---

## 전 주기 작업 순서

### 1단계: 초안 흐름도 생성 및 실시간 뷰어 띄우기 (`grilling`)

보드 저장 위치는 사용자가 지정한 폴더가 없으면 프로젝트 루트의 `.grill-board/`를 기본으로 쓴다.

1. 사용자의 목표·자료에서 인과 화살표가 이어지도록 초안 JSON을 구성해 `init`으로 생성한다(상세 스키마는 [references/schema-and-cli.md](references/schema-and-cli.md)).
   - **좌측 (`spec`: `invariant`, `context`)**: 불변식·물리 가정·시스템 경계·미확정 전제(`assumption`).
   - **중앙 (`milestone`: `h2`, `h3`)**: `M1 ──▶ M2 ──▶ M3` 가로 흐름(`M2`에 `{"to": "M1", "kind": "depends_on"}` 명시) 및 당장 앞선 1~3스텝의 하위 `H3`(`parent: "M1"`). **억지로 H2 개수를 늘리지 않는다** — 문제 파악과 수정·재검증처럼 한 호흡으로 같이 도는 작업은 하나의 H2로 묶고 하위 H3로만 나눈다.
   - **우측 (`spec`: `target`, `deliverable`)**: 정량 통과 목표와 최종 산출물(핵심 Figure·화면). 어느 마일스톤이 어떤 전제를 쓰고 어떤 목표/산출물로 이어지는지 `verifies`·`feeds` 링크를 연결한다.
   - **말풍선 (`grill`: `grill_pin`)**: 한 라운드에 **최대 3~4개**만 `anchor` 대상 노드에 붙여 띄운다.
2. 실시간 뷰어 서버를 백그라운드로 띄운다(AGY에서는 `run_command`의 `IsDaemon: true`, Claude Code에서는 `run_in_background: true` 사용).
   ```bash
   python <스킬 폴더>/scripts/board.py init <보드 폴더> --title "<제목>" --domain research --from-json <초안.json>
   python <스킬 폴더>/scripts/board.py serve <보드 폴더> --port 8765
   ```
   `serve`는 첫 줄에 `{"ok": true, "url": ..., "port": ...}` JSON을 출력한다. 8765 포트가 이미 쓰이고 있으면 빈 포트로 자동 전환하고 `requested_port`와 `note`를 함께 적으므로, 사용자에게는 항상 출력된 `url`을 안내한다.
3. 채팅에는 보드 내용을 길게 복창하지 말고, **`serve`가 출력한 뷰어 주소(`url`)와 말풍선 몇 개를 띄웠는지만 두세 줄로 안내**해 사용자가 보드에서 직접 답변을 적어 복사해 주게 한다.

### 2단계: 사용자의 직접 답변 패치 및 수렴 (`patch`)

사용자가 말풍선에 직접 적은 답변 프롬프트를 보내오면 `patch`로 반영한다.

```bash
python <스킬 폴더>/scripts/board.py patch <보드 폴더> --file <패치.json> --summary "사용자 답변 반영"
```

- 해소된 질문 말풍선과 기각된 대안은 삭제하지 않고 `resolve` 또는 `kill`로 넘긴다(좌하단 기각·해소 이력에 보존되어 버린 대안의 재등장을 막는다).
- 패치 결과 JSON의 `"freeze_ready": true`가 될 때까지 짧은 턴으로 수렴시킨다.
- 사용자가 말풍선에 쓰던 답변 초안은 patch로 보드가 바뀌어도 뷰어에 그대로 남고, 그 말풍선을 해소(`resolve`)하거나 기각(`kill`)할 때만 지워진다.

### 3단계: 종료 게이트 확인 및 Spec 동결 (`freeze`)

활성 `Grill Pin == 0`, 활성 `Assumption == 0`, 모든 `H2`에 검증 게이트(`gate`)가 있고 `to_be_tested` Spec마다 그것을 검증하는 마일스톤의 `verifies` 링크가 있으면 사용자의 확인을 받아 동결한다.

`freeze`는 심문(`grilling`) 단계에서만 쓸 수 있고, 한 번 쓴 버전 번호는 다시 쓸 수 없다(`SPEC_VERSION_EXISTS`). 동결 뒤에 버전을 바꾸려면 5단계를 따른다.

```bash
python <스킬 폴더>/scripts/board.py freeze <보드 폴더> --version v1.0 --reason "초기 심문 완료 및 Spec 동결"
```

### 4단계: 롤링 마일스톤 개정 및 완료 H2 증거 압축 (`executing`)

- **활성 H3 진행 및 다음 H3 펼치기 (`patch`)**: 현재 H3 상태를 갱신하고 다음 1~3스텝 H3를 구체화한다. 새 H3에는 `"zone": "milestone", "kind": "h3", "parent": "<H2 ID>"`를 꼭 적는다. `kind`를 빼면 H2로 해석되고, 동결 뒤에는 새 H2 추가가 `LOCKED_H2_ADD_DENIED`로 거부된다.
- **완료된 H2를 증거(Evidence)로 압축·동결 (`complete-h2`)**:
  ```bash
  python <스킬 폴더>/scripts/board.py complete-h2 <보드 폴더> M1 \
    --summary "격자 수렴 및 기준 해 검증 통과" \
    --metric "rel_err=0.72%" --metric "runtime=18s" \
    --artifact "results/m1_convergence.json" \
    --lock-verified
  ```
  `complete-h2`는 H2마다 한 번만 실행된다(`H2_ALREADY_ARCHIVED`). 그 H2나 하위 H3에 열린 질문 말풍선·변경 제안이 남아 있으면 거부되므로(`H2_OPEN_GRILLS`) 먼저 patch로 해소한다. 동결 뒤 `to_be_tested` Spec을 `locked`로 확정하는 방법은 `--lock-verified`뿐이다.

### 5단계: 반증 발생 시 Spec 버전 변경 제안 (`revising_spec`)

동결된 Spec(`S*`)이나 H2 게이트(`M*`)를 바꿔야 하는 반증이 나오면 절대 직접 덮어쓰지 않고 `propose-spec`으로 변경 제안 말풍선을 띄운다.

```bash
python <스킬 폴더>/scripts/board.py propose-spec <보드 폴더> \
  --to v1.1 \
  --reason "M2 실험 반증 사유" \
  --evidence "results/m2_data.csv" \
  --file <제안서.json>
```
제안서 JSON은 `{"changes": [{"op": "update", "target_id": "S2", "patch": {"gate": "..."}, "reason": "..."}]}` 형식이고, `op`는 `update`·`add`·`kill` 중 하나다(자세한 형식은 [references/schema-and-cli.md](references/schema-and-cli.md)). 제안 말풍선(`P#`)의 내용은 실제 변경 내역에서 자동으로 만들어지며 patch로 고칠 수 없다.

사용자가 제안 말풍선에 승인/조정 의견을 적어 보내면 `signoff-spec`(기각 시 `reject-spec`)으로 닫는다. `signoff-spec`은 제안 뒤에 내용이 바뀌지 않았는지 해시로 확인한 다음 제안 그대로 적용한다. 수치를 조정해야 하면 `reject-spec` 후 새로 제안한다.

## 들어 있는 것과 상세 레퍼런스

- `scripts/board.py`: SSOT(`board.json`) 게이트키퍼·봉인·스냅샷·마크다운 투영 CLI (Python 3 표준 라이브러리).
- `scripts/serve.py`: 실시간 파일 워처 + SSE 푸시 + Semantic Diff + 무단 변조 감시 서버.
- `assets/viewer.html`: 좌→우 2D 흐름도 캔버스 + 스레드식 빨간 질문 말풍선 + 직접 답변 프롬프트 조합기 뷰어.
- [references/schema-and-cli.md](references/schema-and-cli.md): `thread`, `recommendation`, `ask`를 포함한 노드 스키마 및 CLI 레퍼런스.
- [references/lifecycle-guide.md](references/lifecycle-guide.md): 2D 흐름도 설계 및 스레드식 심문 말풍선 작성 패턴.
