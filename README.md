# IndexGate

사내 문서 검색 인덱스를 바꿀 때, 같은 질문으로 현재 버전과 후보의 검색 결과를 비교하는 운영 도구다. 품질이 떨어진 후보는 현행 버전에 영향을 주지 않는다. 두 사람이 동시에 교체를 시도하거나, 승인 직후 다른 배포가 일어나도 한 번에 한 세대만 변경한다.

Python 3.11 이상과 SQLite FTS5가 있는 단일 호스트에서 실행한다. 런타임 Python 패키지 설치, GPU, 모델 가중치, 외부 API 키가 필요 없다.

## 3분 데모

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

실제 배포 전에는 조직의 문서와 독립 검수한 관련성 정답으로 다시 평가해야 한다. 예제 데이터는 작동 확인용으로 직접 만들었다. 로컬 파일시스템과 신뢰할 수 있는 관리자 계정을 전제로 한다. 다중 노드 장애조치, 테넌트 격리, 인증·TLS, 모델 추론, 의미 임베딩, 무제한 트래픽 처리는 이 버전의 범위에 포함되지 않는다.
