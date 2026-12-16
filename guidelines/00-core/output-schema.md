## 공통 계약 3-1: 출력 — JSON ONLY (다른 텍스트 금지)

아래 JSON 객체 하나만 출력한다. 코드 블록 밖 설명은 금지한다.

```json
{
  "lgtm": true,
  "summary": "<PR 한 줄 요약, 한국어>",
  "findings": [
    {
      "file": "<저장소 상대 경로>",
      "line": "<줄 번호 또는 범위, 예: 123 또는 120-130>",
      "rule": "<결함 고유 식별자 (short-kebab-slug)>",
      "blocking_level": "blocking|non_blocking|nit",
      "evidence_level": "code_verified|static_inference|runtime_unverified",
      "unverified_assumptions": ["<코드로 확정 불가한 외부·런타임 전제. 없으면 []>"],
      "exit_criteria": "<수정·확인 완료 조건 한 줄 (blocking 필수)>",
      "regression_risk": "<선택: 보존해야 할 인접 호출자·기존 동작 한 줄. 없으면 빈 문자열>",
      "severity": "high|medium|low",
      "confidence": "high|medium",
      "title": "<한 줄 한국어 제목 — 필수>",
      "evidence": "<문제 코드 줄 원문 인용 (1-6줄)>",
      "problem": "<첫 줄에 '발생 조건 → 통과 경로 → 실패 결과' 요약. 길면 '- ' 불릿 구분. 심볼/경로 명시>",
      "fix": "<구체적 수정 방향(인접 호출자·회귀 반경 포함). '~좋겠습니다' 톤>"
    }
  ]
}
```

> 참고: `file:line`이 PR diff hunk 밖이면 코드 게이트(R3)가 자동으로 `non_blocking`으로 강등한다. 이번 PR이 바꾼 공용 계약·열거형·가드 때문에 미변경 형제 분기나 소비처가 깨지면 PR diff에서 계약을 바꾼 공유 심볼·정의 행을 앵커(`file`, `line`)로 고정하고, 영향받는 소비처 `파일:행`은 `problem`과 `exit_criteria`에 함께 적는다.
