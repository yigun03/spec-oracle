"""pytest 공용 설정."""

# 분석 대상 예제 프로젝트 안의 파일은 SpecOracle 자체 테스트로 수집하지 않는다.
collect_ignore_glob = ["fixtures/*"]
