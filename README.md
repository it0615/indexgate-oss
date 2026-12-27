# IndexGate

[![IndexGate CI](https://github.com/it0615/indexgate-oss/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/it0615/indexgate-oss/actions/workflows/ci.yml)

사내 문서 검색 인덱스를 바꿀 때, 같은 질문으로 현재 버전과 후보의 검색 결과를 비교하는 운영 도구다. 품질이 떨어진 후보는 현행 버전에 영향을 주지 않는다. 두 사람이 동시에 교체를 시도하거나, 승인 직후 다른 배포가 일어나도 한 번에 한 세대만 변경한다.

Python 3.11 이상과 SQLite FTS5가 있는 단일 호스트에서 실행한다. 런타임 Python 패키지 설치, GPU, 모델 가중치, 외부 API 키가 필요 없다.

## 측정 결과

같은 문서를 두 분석기로 색인해 비교했다. `unicode61`은 띄어쓰기 단위로 찾는 기본값이다. `hangul-bigram`은 한글을 두 글자씩 겹쳐 나눠 `출입카드를`로도 `출입카드`를 찾는다. 모든 자료는 AI가 쓴 합성 자료이며 실제 사용자 질의가 아니다.

| 평가셋 | 질의 / 문서 | nDCG@5 기본 → 2글자 | Recall@5 기본 → 2글자 | nDCG 차이 95% 구간 | 승 / 패 / 무 (nDCG) |
| --- | ---: | ---: | ---: | ---: | ---: |
| **기존** 릴리스 질의 | 36 / 40 | .979 → .989 | .972 → .986 | .000 ~ .032 | 1 / 0 / 35 |
| **기존** 한국어 진단 (이미 본 자료) | 16 / 40 | .164 → .317 | .188 → .406 | .047 ~ .275 | 5 / 0 / 11 |
| **새** 한국어 평가셋 (측정 전 커밋) | 68 / 64 | .331 → .821 | .368 → .863 | .382 ~ .598 | 41 / 1 / 26 |

68개 중 44개가 2글자 분할이 고치는 표기 차이를 겨냥한 질의이므로, 개선 방향만 믿고 크기는 믿지 않아야 한다. 아래는 결과를 본 뒤 나눈 **사후 분해**다.

| 새 평가셋 사후 분해 | 질의 | nDCG@5 기본 → 2글자 | Recall@5 기본 → 2글자 |
| --- | ---: | ---: | ---: |
| 전체 | 68 | .331 → .821 | .368 → .863 |
| 표기 차이 `COL`·`KEY`·`MIX` | 44 | .461 → .992 | .523 → 1.000 |
| 다른 낱말·복수 정답 `SYN`·`MUL` | 24 | .093 → .509 | .083 → .611 |
| 전체, 의심 라벨 3개 제외 | 68 | .331 → .816 | .368 → .870 |

- **새 평가셋은 기존 진단보다 쉽다.** 문서와 질의를 같은 AI가 써서 겹치는 낱말이 많다. 두 값을 합치거나 실제 성능으로 읽으면 안 된다.
- **다른 낱말로 물으면 여전히 약하다.** 새 평가셋의 바꿔 말한 질문 14개는 Recall@5가 .500이고 7개는 정답을 하나도 찾지 못했다.
- **답이 없는 질문에도 결과를 더 자주 낸다.** 16개 중 결과가 나온 질문이 4개에서 14개로 늘었다. 관련도 하한은 없다.
- **비용이 는다.** 합성 문서 10,000건에서 파일은 5.01MB에서 6.27MB로, 검색 p95는 2.82ms에서 6.24ms로 늘었다.

[측정 조건과 유형별 결과](benchmarks/README.md#한국어-분석기-비교) · [새 평가셋의 규칙과 의심 라벨](fixtures/heldout_ko/README.md)

## 3분 데모

```sh
git clone https://github.com/it0615/indexgate-oss.git
cd indexgate-oss
```

저장소 루트에서 실행한다. 새 임시 디렉터리를 사용하므로 기존 상태는 건드리지 않는다.

```sh
STATE="$(mktemp -d)"
ig() { python3 -m indexgate --state "$STATE" "$@"; }
field() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

ig init --suite fixtures/queries.jsonl
BASE="$(ig build --corpus fixtures/baseline.jsonl | field content_id)"
R0="$(ig evaluate --candidate "$BASE" | field report_id)"
ig promote --report "$R0" --expect-generation 0

NEXT="$(ig build --corpus fixtures/candidate.jsonl | field content_id)"
R1="$(ig evaluate --candidate "$NEXT" | field report_id)"
ig promote --report "$R1" --expect-generation 1
ig status

BAD="$(ig build --corpus fixtures/regressed.jsonl | field content_id)"
RBAD="$(ig evaluate --candidate "$BAD" | field report_id)"
# 의도한 거절이다. 후보를 평가할 수 있어도 운영에 반영할 수 없는 경우다.
if ig promote --report "$RBAD" --expect-generation 2; then
  echo "Unexpected promotion" >&2
else
  ig status
fi
ig rollback --expect-generation 2
ig history
```

예상되는 활성 버전은 기준 → 정상 후보 → 기준 순이다. 거절은 세대 번호를 바꾸지 않는다. 마지막 이력에는 성공한 상태 전이 세 건이 남는다. 한 번 더 원복하면 직전 원복을 되돌린다.

### 한국어 분석기로 바꾸기

위 데모의 셸에서 이어서 실행한다. 원복한 뒤이므로 현재 세대는 3이다.

```sh
KO="$(ig build --corpus fixtures/candidate.jsonl --analyzer hangul-bigram | field content_id)"
RKO="$(ig evaluate --candidate "$KO" | field report_id)"
ig compare --report "$RKO"
ig promote --report "$RKO" --expect-generation 3
ig search --query "출입카드를 분실했어요"
```

`compare`는 두 버전의 분석기, 질의별 승·패·무, 시드를 고정한 짝지은 부트스트랩 95% 구간을 보여 준다. 순위가 나빠진 질의를 먼저 싣는다. 참고용이며 승격 조건은 바꾸지 않는다.

분석기는 색인 파일과 버전 ID에 들어 있다. 검색할 때 따로 고르지 않으며, 질의에는 항상 색인과 같은 분석기를 쓴다. v0.1.0에서 만든 색인은 변환 없이 `unicode61`로 열린다.

## 검색과 평가

문서 입력은 `{"id":"...","title":"...","text":"..."}` 형식의 JSONL이다. 평가 입력은 각 줄에 `id`, `query`, 정답 문서 ID 목록 `relevant`를 갖는다. 문서를 ID 순서로 정규화하고 검색기 설정을 함께 해시한다. 같은 상태에서는 항상 같은 평가셋·정책으로 버전을 비교한다. 평가셋을 바꿀 때는 별도 상태 디렉터리에서 검증을 시작한다.

| 배포 조건 | 기본값 |
| --- | --- |
| 상위 5개 결과의 평균 nDCG | 0.80 이상 |
| 상위 5개 결과의 평균 Recall | 0.85 이상 |
| 현재 버전과 비교한 각 지표의 변화 | 각각 −0.02 이상 |
| 평가 후 배포 전 버전 변경 | 현재 세대와 보고서의 기준 세대가 일치해야 함 |

관련 문서를 후보에서 삭제해도 Recall의 정답 수는 원래 값을 유지한다. 최초 배포에는 비교할 현행 버전이 없어 절대 기준 두 개를 적용한다. 보고서의 원래 기준 세대까지 다시 확인하므로 A→B→A로 돌아온 상황에서도 옛 보고서를 재사용할 수 없다.

읽기 전용 HTTP 앱은 다음 명령으로 실행한다. 초기화된 상태가 있어야 실제 검색이 준비된다.

```sh
python3 -m indexgate --state "$STATE" serve --host 127.0.0.1 --port 8080
# 다른 터미널에서
curl -s http://127.0.0.1:8080/healthz
curl -s http://127.0.0.1:8080/readyz
curl -sG http://127.0.0.1:8080/v1/search --data-urlencode 'q=UPS' --data 'k=5'
```

관리 명령은 호스트의 파일 쓰기 권한을 가진 운영자가 CLI로 실행한다. HTTP에는 승격·원복 경로가 없다. 장애가 발생하면 준비 상태와 `history`를 확인하고, 변환 전후 세대 번호와 보고서 식별자를 보존한다.

## 재현 및 운영 자료

- [검증 결과와 한계](docs/verification.md)
- [운영 및 오프라인 설치](docs/operations.md)
- [동결한 벤치마크 설계](docs/benchmark-protocol.md)
- [10단계 요구사항과 테스트 기준](docs/superpowers/specs/2026-12-06-indexgate-design.md)
- [구현 계획](docs/superpowers/plans/2026-12-06-indexgate.md)과 [기술 선택 근거](docs/architecture-decisions.md)

`hangul-bigram`은 형태소 분석이나 의미 검색이 아니다. 한 글자 검색어는 그 글자로 시작하는 말만 찾는다. `unicode61`은 NFD로 분해된 한글을 정규화하지 않는다.

실제 배포 전에는 조직의 문서와 독립 검수한 관련성 정답으로 다시 평가해야 한다. 예제 데이터는 작동 확인용으로 직접 만들었다. 로컬 파일시스템과 신뢰할 수 있는 관리자 계정을 전제로 한다. 다중 노드 장애조치, 테넌트 격리, 인증·TLS, 모델 추론, 의미 임베딩, 무제한 트래픽 처리는 이 버전의 범위에 포함되지 않는다.

## 라이선스

[MIT](LICENSE)
