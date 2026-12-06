# IndexGate 0.1.0 독립 검증 기록

2026-12-06 · 단일 호스트, 자체 제작 운영 문서 40개, 동결 질의 36개. 별도 한국어 표현 진단 16개는 배포 판단에서 제외했다. 검증자는 설계서, Python 소스, SQLite 갱신 트랜잭션, CLI·WSGI, 테스트, 패키지·컨테이너 구성과 벤치마크 코드를 읽고 직접 시험했다.

## 재현 조건 및 결과

| 실험 | 실행 및 관찰 |
| --- | --- |
| 단위·통합 | `python3.11 -m unittest discover -s tests -v`. 38개 성공. Python 3.11.14, SQLite 3.53.0, Darwin 27.2.0 arm64. |
| README 데모 | 새 로컬 상태에서 README 첫 번째 셸 예제를 실행했다. 세대 1 기준 → 2 후보 → 3 기준, 회귀 후보의 승격 오류는 `quality_gate_failed`, 최종 성공 이벤트는 3건이었다. |
| 별도 CLI 교차시험 | 모든 호출을 새 Python 프로세스로 실행했다. 네 보고서의 SHA-256을 재계산하고 조회된 ID 목록과 원래 qrels로 질의별 nDCG·Recall 및 macro 평균을 독립 재계산했다. 동일 보고서를 동시에 승인한 두 프로세스 중 1개만 반영됐다. A→B→A 후 과거 보고서는 이전 세대 1과 실제 세대 3 모두에서 거절됐다. 복구된 상위 결과는 36/36 질의에서 기준과 동일했다. 임시 후보 파일 손상 후 승인 거절 시 포인터·감사 이력이 모두 그대로였다. |
| 품질 | 기준 nDCG/Recall 0.95925/0.95833, 정상 후보 0.97851/0.97222, 퇴행 후보 0.60865/0.60185. 상대 하락만 있는 후보는 0.90369/0.90278로 절대 하한을 넘고도 거절됐다. 별도 한국어 진단의 후보는 0.16443/0.18750이었다. |
| 벤치마크 | `python3.11 scripts/benchmark.py --repeats 5 --scale --output independent.json`. 기준·후보별 새 상태 5회, 각 회마다 예열 36건과 실측 36건을 분리했다. 두 버전 각각 180건이다. 규모 실험은 40·1,000·10,000건이며 추가 문서는 검색 주제와 무관한 합성 데이터다. 원자료의 표본 수, nearest-rank p50/p95, 소스·fixture 해시를 대조했다. 지연은 인프로세스 검색에서 registry 조회와 파일 검증까지 포함하며 CLI 시작과 HTTP 왕복은 포함하지 않는다. OS 캐시는 초기화하지 않았다. |
| 배포 파일 | 빌드 도구가 준비된 환경에서 `python3.11 -m pip wheel --no-build-isolation --no-deps --no-index . -w wheelhouse`로 wheel을 생성했다. `INDEXGATE_PYTHON=python3.11 sh scripts/smoke_wheel.sh wheelhouse/indexgate-0.1.0-py3-none-any.whl`로 빈 가상환경에 설치했다. `pip check`, 모듈과 CLI 진입점, 최초 승격 후 세대 1을 확인했다. |
| HTTP·컨테이너 | WSGI 요청의 준비 전/후, 검색 내용, 오류 응답, 관리 경로 부재를 시험했다. `docker compose config --quiet`는 성공했다. 이 검증 셸에서는 실제 CLI 리스너의 loopback bind가 EPERM, Docker daemon 접근이 거절됐다. 별도 CI 결과는 릴리스 기록에서 구분한다. |

## 설계 10단계 추적

테스트 메서드는 저장소의 `tests/test_*.py`에서 이름으로 찾을 수 있다. T01–T14는 행위별 식별자다. T14 같은 문서 검사는 unittest 개수에 포함하지 않았다.

| 단계 | 기준·요구사항 | 테스트와 관찰 | 판정 |
| --- | --- | --- | --- |
| 01 문제와 시장 | AC01, FR10 | T01 README 운영 순서와 T10 `test_frozen_quality_distinguishes_releases_using_ranked_results`. 품질 판정·승격·원복을 빈 상태에서 독립 실행. 채용 표본의 수집·시장 대표성은 이 기능 시험 대상에서 제외. | 운영 시나리오 충족 |
| 02 요구사항 | AC02, FR01·08 | T02 `test_init_freezes_suite_and_does_not_reset_active_state`, `test_corpus_rejects_values_outside_document_schema`, `test_suite_rejects_missing_and_duplicate_ground_truth`. T09 `test_cli_invalid_argument_and_initialization_errors_are_json`. T14 설계 추적표의 FR01–10·NFR01–04 모두 AC/T 번호와 연결. | 충족 |
| 03 구조 설계 | AC03, FR02·05·06, NFR01 | T03 `test_event_write_failure_also_rolls_back_active_pointer`에서 감사 기록 삽입 실패를 유도한 뒤 포인터와 이력 모두 불변. T06 `test_report_identity_covers_quality_baseline_and_queries`. | 충족 |
| 04 데이터와 검색 | AC04, FR02·03, NFR03 | T04 `test_content_identity_ignores_record_and_key_order`, `test_literal_rank_weights_title_and_resolves_ties_by_id`, `test_build_snapshot_survives_source_change_and_reuses_identical_artifact`. T11 `test_artifact_checksum_failure_prevents_promotion_and_rebuild`. | 충족 |
| 05 품질 판정 | AC05, FR04·09 | T05 `test_rank_two_partial_relevance_keeps_unmatched_doc_in_denominator`, `test_rank_after_five_and_empty_ranking_contribute_zero`, `test_initial_absolute_thresholds_are_inclusive`, `test_relative_thresholds_are_inclusive`. T10 결과는 위 4개 독립 집계와 일치. | 충족 |
| 06 승인과 복귀 | AC06, FR05·06·07 | T06 `test_stale_generation_and_stale_baseline_are_rejected_after_aba`. T07 `test_competing_writers_can_commit_only_one_transition_from_same_generation`. T08 `test_reopened_store_recovers_rank_order_on_rollback_and_can_undo_it` 및 CLI 별도 프로세스 원복 36/36. | 충족 |
| 07 CLI와 HTTP | AC07, FR03·08, NFR02 | T09 `test_http_liveness_and_readiness_follow_activation`, `test_http_search_uses_the_same_active_snapshot_as_cli`, `test_http_has_no_write_routes`. | CLI·WSGI 충족 |
| 08 통합과 장애 | AC08, FR06·07, NFR01·04 | T03, T06–T09, T11 `test_report_payload_tampering_is_detected`, `test_rollback_checksum_failure_keeps_current_release`. 실제 전원 차단 내구성은 시험하지 않았다. | 명시된 로컬 시나리오 충족 |
| 09 벤치마크·오프라인 | AC09, FR04·09·10, NFR02·03 | T10 `test_operations_recover_rankings_and_serialize_contenders`, `test_scale_option_measures_larger_artifacts_with_the_same_suite`. T12 wheel 설치·활성화. T13 `test_repeated_runs_produce_the_same_quality_and_rankings`와 독립 재측정. | 소스·wheel 충족. 격리 컨테이너 실행은 별도 |
| 10 릴리스 인수 | AC10, FR10, NFR04 | T01 README 운영 절차, T12 wheel 스모크, T13 반복 결과, T14 코드·지표 입력 해시와 배포 문서 상대링크 대조. | 로컬 검증. 원격 PR·릴리스 상태는 별도 기록 |

## 검증 범위

검증한 실행 입력 집합의 SHA-256은 `46187e89375ef5ac6568ea56617895acdbd25a176ca52504eabebd8ecd7b1d74`이다. `indexgate/*.py`, `tests/*.py`, `scripts/*.py`, `scripts/*.sh`, `fixtures/*.jsonl`, `pyproject.toml`, `Dockerfile`, `compose.yaml`, `.github/workflows/ci.yml`, `.dockerignore`를 상대경로 사전순으로 정렬했다. 각 파일의 소문자 SHA-256, 공백 두 개, 파일 경로, LF를 UTF-8로 이어 붙여 다시 SHA-256을 계산했다. 검증 문서 자체와 출력 JSON은 제외했다.

이 결과가 입증하는 범위는 단일 장비에서 동일 질의·판정 정책으로 현행 버전을 관리하는 동작이다. 외부 고객 트래픽, 실제 한국어 질의 일반화, 여러 호스트 간 동시성, 고객 배포 실적과 가용성 보장은 검증하지 않았다.
