# grill-board

연구·개발 프로젝트의 **불변 정답지(Frozen Spec)**와 **살아 있는 마일스톤(Living Milestone)**을 **좌→우 2D 무한 캔버스 흐름도**로 펼치고, 결정이 필요한 지점에만 **스레드(Threads) 식 짧은 호흡의 빨간 질문 말풍선**을 띄워 사용자와 빠르게 합의·검증하는 에이전트 스킬 및 로컬 뷰어다.

외부 패키지나 `npm` 빌드 없이 **Python 3 표준 라이브러리만으로** 동작한다.

## 왜 만들었나

1. **채팅 문답의 한계 극복 (`grill-me`의 2D 확장)**: 채팅으로만 질문 열 개를 주고받으면 사람은 전체 그림을 놓친다. `grill-board`는 에이전트가 먼저 **`전제·경계 ──▶ STEP 1 ──▶ STEP 2 ──▶ 목표·산출물`** 흐름도를 그리고, 자기가 임의로 가정한 칸(`AI 가정`, 노랑 점선)과 질문(`질문 말풍선`, 빨강)을 해당 노드 바로 아래에 띄운다.
2. **스레드식 짧은 호흡 + 직접 쓰는 답변 조합기**: 단순 1줄 포스트잇(맥락 실종)이나 빽빽한 줄글(가독성 붕괴) 대신, 말풍선마다 **1~2문장씩 끊어 읽히는 맥락(`thread`) + 구체적 추천 방향과 이유(`recommendation`)**를 제시한다. 사용자는 객관식 버튼 대신 말풍선 안 입력창에 자기 생각을 직접 적고(또는 `⏭ 패스 — 추천대로 위임`), 우측 하단 조합기 버튼 한 번으로 `[질문 맥락 + 내 답변]` 프롬프트를 복사해 에이전트에게 넘긴다.
3. **보상 해킹(조용한 스펙 타협) 원천 차단**: 모든 말풍선과 가정이 정리되어 `freeze`하면 Spec 노드 전체와 H2 검증 게이트에 **SHA-256 해시 봉인(`locked_seal.json`)**이 걸린다. 작업이 막혔을 때 에이전트가 몰래 목표 수치를 낮추거나 Spec을 덧붙이려 하면 CLI가 거부(종료 코드 `2`)하고, 파일을 직접 건드리거나 봉인 파일을 지우면 뷰어 상단에 `SPEC MUTATION DETECTED` 경보가 뜬다. 실험 반증으로 스펙을 바꿔야 할 때는 반드시 `propose-spec` → 사용자 승인(`signoff-spec`) 절차를 거쳐 버전 이력을 남긴다.
4. **롤링 웨이브 & 완료 증거 압축**: 당장 앞선 하위 스텝(`H3`) 1~3개만 펼치고, 완료된 상위 마일스톤(`H2`)은 핵심 수치와 산출물 경로만 남긴 **완료 증거(Frozen Evidence)**로 압축해 컨텍스트 오염을 막는다. 패치·동결 때마다 타 세션과 Git에서 바로 읽을 수 있는 `SPEC.md`(`specs/SPEC_v1.x.md`)와 `MILESTONE.md`가 자동 생성된다.

## 설치

### Claude Code 플러그인으로 설치

```bash
/plugin marketplace add Gudals0320/grill-board
/plugin install grill-board@grill-board
```

### Antigravity / Codex / `.agents/skills` 폴더로 설치

`skills/grill-board` 폴더를 전역 스킬 경로(예: `~/.gemini/antigravity-cli/skills/grill-board` 또는 `~/.agents/skills/grill-board`)나 프로젝트의 `.agents/skills/grill-board`에 복사(또는 심볼릭 링크)한다.

```bash
git clone https://github.com/Gudals0320/grill-board.git
```

## 구성

```
skills/grill-board/
  SKILL.md                        에이전트 실행 지침 (5대 원칙, 말풍선 문체 규칙, 전 주기 5단계)
  scripts/
    board.py                      단일 SSOT(board.json) 게이트키퍼·봉인·스냅샷·마크다운 투영 CLI
    serve.py                      실시간 파일 워처 + SSE 푸시 + Semantic Diff 로컬 서버
  assets/
    viewer.html                   오프라인 단일 파일 2D 무한 캔버스 뷰어(드래그 이동·휠 즉시 줌)
  references/
    schema-and-cli.md             JSON 스키마 및 명령어·종료 코드 레퍼런스
    lifecycle-guide.md            2D 흐름도 설계 및 스레드식 말풍선 작성 가이드
```

## CLI 직접 실행 예시

```bash
# 1. 초안 보드 생성 및 실시간 무한 캔버스 뷰어 실행 (출력된 url로 접속, 8765가 쓰이고 있으면 빈 포트로 자동 전환)
python skills/grill-board/scripts/board.py init .grill-board --title "프로젝트 제목" --from-json init.json
python skills/grill-board/scripts/board.py serve .grill-board --port 8765 --open

# 2. 사용자 답변 패치 반영 (재생성 금지, 부분 패치 및 기각 이력 보존)
python skills/grill-board/scripts/board.py patch .grill-board --file patch.json --summary "1차 피드백 반영"

# 3. 종료 게이트(열린 질문 0, 미확정 가정 0) 통과 후 Spec v1.0 동결
python skills/grill-board/scripts/board.py freeze .grill-board --version v1.0 --reason "초기 심문 완료"

# 4. 완료된 H2 마일스톤을 핵심 수치 증거로 압축·봉인
python skills/grill-board/scripts/board.py complete-h2 .grill-board M1 \
  --summary "기준 해 검증 통과" --metric "rel_err=0.72%" --artifact "results/m1.json" --lock-verified

# 5. 실험 반증 발생 시 Spec 버전 변경 제안 및 승인/기각
python skills/grill-board/scripts/board.py propose-spec .grill-board \
  --to v1.1 --reason "반증 사유" --evidence "results/m2.csv" --file proposal.json
python skills/grill-board/scripts/board.py signoff-spec .grill-board --note "사용자 승인"
```

## 테스트

```bash
python -m unittest discover -s tests -v
```

## 라이선스

[MIT](LICENSE)
