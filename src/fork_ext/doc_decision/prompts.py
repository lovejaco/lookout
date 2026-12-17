"""Decision 2 질문 스키마·응답 파서·Focus Lens 조립 — [fork-only: doc_decision].

H2(사전 레이더 14문항)와 H3(지적별 4문항) 질문은 Step 1 실측(HTTP 200 40/40)과 같은
`noul`/`score`/`choice` 스키마를 쓴다. 렌즈에는 화이트리스트 열거값·클램프 수치·고정
한국어 설명만 들어간다 — 모델 응답 문자열은 프롬프트에 그대로 넣지 않는다.
"""
import math
import os

ANCHOR = "\nFinding rules:\n"

NOUL_AXES = (
    "q_internal_contradiction",
    "q_nongoal_leak",
    "q_agent_branch_ambiguity",
    "q_missing_key_contract",
    "q_state_transition_gap",
    "q_error_edge_gap",
    "q_untestable_ac",
    "q_stale_artifact_drift",
    "q_migration_compat_gap",
    "q_ungrounded_assumption",
)

AXIS_DESC_KO = {
    "q_internal_contradiction": "문서 내부·교차 문서 간 규칙·조건·수치가 서로 충돌하는지",
    "q_nongoal_leak": "비목표·제외 범위로 선언한 항목이 다른 문서의 구현·검증 요구로 새는지",
    "q_agent_branch_ambiguity": "코딩 에이전트가 두 가지 이상 동작 중 하나를 추정해야 하는 미결정 분기가 있는지",
    "q_missing_key_contract": "키 이름·값 형식·저장/삭제 규칙·데이터 출처 같은 구현 계약이 빠졌는지",
    "q_state_transition_gap": "상태 전이·취소/복귀·실행 순서 규칙이 누락되거나 충돌하는지",
    "q_error_edge_gap": "실패·재시도·캐시 만료·경계값 동작이 미정의이거나 충돌하는지",
    "q_untestable_ac": "Feature/AC/TC 가 요구사항을 실제로 검증하지 못하는지",
    "q_stale_artifact_drift": "삭제·변경된 기능·UI·규칙의 옛 내용이 다른 문서에 남아 있는지",
    "q_migration_compat_gap": "기존 사용자·데이터·구버전 호환·이관 규칙이 누락되거나 충돌하는지",
    "q_ungrounded_assumption": "미확정 항목을 확정처럼 적었거나 문서마다 확정 여부가 다른지",
}

PRIMARY_RISKS = (
    "cross_doc_contradiction",
    "missing_contract",
    "state_or_logic_error",
    "untestable_spec",
    "stale_or_nongoal_drift",
    "ready_no_major_risk",
)

VERDICTS = ("confirm_blocking", "confirm_should_fix", "reject_fp")

_NOUL_INSTRUCTIONS = {
    "q_internal_contradiction": (
        "동일 문서 내부 또는 같은 에픽 내 문서(PRD, Spec, Feature, AC, 설계 문서) 사이에 "
        "서로 양립할 수 없는 규칙·조건·수치·판정 기준 충돌이 직접 텍스트로 확인되는가?"
    ),
    "q_nongoal_leak": (
        "문서에서 명시적으로 비목표(Non-goal), 제외 범위, 또는 별도 후속 과제로 선언한 항목이 "
        "다른 섹션이나 Feature/AC 시나리오에서 구현·검증 요구사항으로 모순되게 포함되어 있는가?"
    ),
    "q_agent_branch_ambiguity": (
        "코딩 에이전트가 추가 질문 없이 이 문서만 보고 구현할 때, 핵심 분기 동작이 명확히 닫혀 있지 않아 "
        "서로 다른 두 가지 이상 동작 중 하나를 임의 추정해야 하는 결정 공백이 존재하는가?"
    ),
    "q_missing_key_contract": (
        "구현에 필수적인 식별자, 설정/플래그 키 이름, 값 형식, 저장·삭제 규칙, 또는 데이터 출처 계약이 "
        "문서에 정의되지 않아 개발자가 임의로 정해야 하는가?"
    ),
    "q_state_transition_gap": (
        "화면 이동·취소·복귀, 상태 전이, 실행 순서, 또는 다중 서버/동시성 처리 규칙에 "
        "누락이나 서로 충돌하는 정의가 있는가?"
    ),
    "q_error_edge_gap": (
        "실패·오류·재시도·캐시 간격/만료·유예 기간·경계값 동작이 미정의되었거나 "
        "다른 문서의 조건(예: dev 환경 제약)과 충돌하는가?"
    ),
    "q_untestable_ac": (
        "Feature/AC/TC 시나리오가 PRD 요구사항을 실제로 검증하지 못하거나(핵심 조건 누락, 잘못된 검증 수단, "
        "삭제된 UI 참조, 테스트 환경 제약과 모순) 검증 기준이 모호한가?"
    ),
    "q_stale_artifact_drift": (
        "이미 삭제되거나 변경된 기능·UI·규칙·상태의 옛 내용이 다른 문서나 시나리오, 충족 표에 그대로 남아 "
        "최신 결정과 어긋나는가?"
    ),
    "q_migration_compat_gap": (
        "기존 사용자, 기존 데이터, 구버전 호환성, 이관/마이그레이션 또는 기존 경로 범위 규칙에 "
        "누락이나 충돌이 있는가?"
    ),
    "q_ungrounded_assumption": (
        "아직 미확인·미확정 상태인 항목(계측/외부 API/충족 여부 등)을 확정·완료된 것처럼 표기하거나 "
        "문서마다 확정 여부가 서로 다르게 적혀 있는가?"
    ),
}


def h2_questions() -> dict:
    """사전 레이더 14문항: noul 10 + score 3 + choice 1 (`c_review_depth` 제외)."""
    qs = {k: {"type": "noul", "instructions": _NOUL_INSTRUCTIONS[k]} for k in NOUL_AXES}
    qs["s_contradiction_severity"] = {
        "type": "score",
        "instructions": "문서 내부 및 교차 문서 간 논리 모순·충돌의 심각도를 0~4로 채점하세요.",
        "criteria": [
            "0: 모순이나 충돌 없음",
            "1: 사소한 표현 차이만 있으며 구현에는 영향 없음",
            "2: 권장 보완 수준의 경미한 불일치 또는 시나리오 누락 존재",
            "3: 구현자 간 해석이 갈릴 수 있는 명확한 문서 충돌 또는 핵심 계약 누락 존재",
            "4: 다수의 치명적 모순·계약 부재로 현재 상태에서는 개발 착수 불가",
        ],
    }
    qs["s_agent_readiness"] = {
        "type": "score",
        "instructions": ("이 문서 PR만으로 에이전틱 코딩(AI 코딩 에이전트)에 즉시 구현을 맡겼을 때 "
                         "구현이 산으로 가지 않을 준비도를 0~4로 채점하세요."),
        "criteria": [
            "0: 착수 불가 — 핵심 모순·미정의 계약 때문에 에이전트가 반드시 잘못된 동작을 구현함",
            "1: 위험 높음 — 주요 결정 공백·충돌이 여러 건 있어 사람 확인 없이는 구현 이탈 가능성이 매우 높음",
            "2: 보통 — 핵심 흐름은 있으나 일부 경계·시나리오·계약 보완이 필요함",
            "3: 양호 — 경미한 보완 사항만 있고 핵심 구현 계약은 대체로 명확함",
            "4: 즉시 착수 가능 — 모순·모호성 없이 구현과 테스트 기준이 완결됨",
        ],
    }
    qs["s_testability"] = {
        "type": "score",
        "instructions": "문서의 Feature/AC/요구사항 충족 기준이 실제로 검증 가능한 정도를 0~4로 채점하세요.",
        "criteria": [
            "0: 검증 불가 — 핵심 시나리오가 요구사항/환경과 정면 충돌하거나 대부분 누락",
            "1: 미흡 — 주요 분기나 실패/경계 케이스 검증이 여러 곳에서 누락되거나 어긋남",
            "2: 부분 가능 — 기본 시나리오는 있으나 일부 전제 조건이나 경계 검증이 빠짐",
            "3: 양호 — 대부분 검증 가능하며 사소한 보강만 필요",
            "4: 완결 — 모든 핵심·예외 요구사항이 모순 없이 테스트 가능",
        ],
    }
    qs["c_primary_risk"] = {
        "type": "choice",
        "instructions": "이 문서 PR에서 개발 착수 전 가장 우선적으로 해결해야 할 핵심 리스크 유형 하나를 선택하세요.",
        "criteria": {
            "cross_doc_contradiction": "PRD·Spec·Feature·설계 문서 간 규칙/수치/판정 기준이 서로 충돌함",
            "missing_contract": "키·데이터 형식·저장/삭제·예외 처리 등 구현 필수 계약이 정의되지 않음",
            "state_or_logic_error": "상태 전이·취소/복귀·캐시·동시성 등 논리 규칙에 결함이나 모순이 있음",
            "untestable_spec": "Feature/AC 시나리오가 요구사항을 제대로 검증하지 못하거나 환경 제약과 충돌함",
            "stale_or_nongoal_drift": "삭제된 기능/비목표/미확정 항목이 다른 문서에 잘못 남아 있음",
            "ready_no_major_risk": "개발·에이전틱 코딩 착수를 막을 만한 주요 결함이 없음",
        },
    }
    return qs


def _cap(value, n: int = 600) -> str:
    text = str(value or "").replace("\r", " ")
    return text if len(text) <= n else text[:n] + "…"


def h3_questions(findings: list[dict]) -> dict:
    """지적 1건당 grounded·false_alarm_rule(noul), verdict(choice), agent_impact(score)."""
    qs: dict = {}
    for f in findings:
        fid = int(f["id"])
        desc = (
            f"[후보 지적 #{fid}] 파일={_cap(f.get('file'), 200)}:{_cap(f.get('line'), 40)} | "
            f"심각도={_cap(f.get('severity'), 20)} | 유형={_cap(f.get('category'), 40)}\n"
            f"- 제목: {_cap(f.get('title'), 200)}\n"
            f"- 문제: {_cap(f.get('problem'))}\n"
            f"- 근거 주장: {_cap(f.get('evidence'))}\n"
            f"- 영향: {_cap(f.get('impact'))}\n"
            f"- 필요 결정: {_cap(f.get('required_decision'))}"
        )
        qs[f"f{fid}__grounded"] = {
            "type": "noul",
            "instructions": (
                f"{desc}\n\n"
                "위 지적의 문제와 근거 주장이 제공된 현재 PR 문서(Diff 및 동일 에픽 문서)의 실제 텍스트에 의해 "
                "직접 뒷받침되는가? (근거가 문서와 다르거나, 문서에 없는 내용을 추측했거나, 이미 문서에 명확히 적혀 있다면 false)"
            ),
        }
        qs[f"f{fid}__false_alarm_rule"] = {
            "type": "noul",
            "instructions": (
                f"{desc}\n\n"
                "위 지적이 다음 거절 사유 중 하나에 해당하는가? "
                "(1) 문서에서 명시적으로 비목표/제외/후속 과제로 둔 항목을 누락으로 지적, "
                "(2) 문서 밖 미열람 코드·DB·런타임 동작 추측, "
                "(3) 텍스트 근거 없는 가정('만약 ~라면'), "
                "(4) 체크리스트성/주관적 취향 지적, "
                "(5) 현재 문서에서 이미 해소되어 사실과 다름."
            ),
        }
        qs[f"f{fid}__verdict"] = {
            "type": "choice",
            "instructions": f"{desc}\n\n현재 제공된 PR 문서 기준으로 위 지적에 대한 최종 검증 판정을 선택하세요.",
            "criteria": {
                "confirm_blocking": "문서 텍스트로 명확히 입증되며, 해결하지 않으면 개발자/에이전트가 서로 다른 동작을 구현할 치명적 결함",
                "confirm_should_fix": "문서 텍스트로 입증되는 실질적 보완·테스트 공백이지만 핵심 구현 충돌까지는 아님",
                "reject_fp": "문서 근거 불일치·이미 해결됨·명시적 비목표/후속 범위·과잉 추론·사소한 취향이므로 기각해야 함",
            },
        }
        qs[f"f{fid}__agent_impact"] = {
            "type": "score",
            "instructions": (f"{desc}\n\n이 지적을 방치한 채 에이전틱 코딩이나 개발을 진행했을 때 "
                             "실제 구현 오류/이탈이 발생할 위험도(0~4)를 채점하세요."),
            "criteria": [
                "0: 거짓 경보/오탐 — 현재 문서에서 문제가 성립하지 않거나 이미 해결됨",
                "1: 매우 낮음 — 사소한 표현·취향 수준으로 구현에 영향 없음",
                "2: 중간 — 테스트/검증 공백이나 경미한 정합성 보완 필요",
                "3: 높음 — 구현 세부 동작이나 예외 처리가 불명확해 잘못 구현될 가능성이 큼",
                "4: 치명적 — 문서 간 직접 모순 또는 필수 계약 부재로 구현 불가/확실한 오동작 유발",
            ],
        }
    return qs


# ---- 응답 파서 (Step 1 실측 포맷) ----------------------------------------------
def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def extract_answers(resp: dict) -> dict:
    if not isinstance(resp, dict):
        return {}
    ans = resp.get("answers") or resp.get("decisions") or resp.get("results") or {}
    return ans if isinstance(ans, dict) else {}


def noul_prob(ans) -> float | None:
    if not isinstance(ans, dict):
        return None
    for k in ("noul", "probability", "yesProbability", "trueProbability", "value"):
        if _is_num(ans.get(k)):
            return float(ans[k])
    if isinstance(ans.get("noulAnswer"), dict):
        return noul_prob(ans["noulAnswer"])
    return None


def score_val(ans) -> float | None:
    if not isinstance(ans, dict):
        return None
    for k in ("score", "expectedScore", "value"):
        if _is_num(ans.get(k)):
            return float(ans[k])
    if isinstance(ans.get("scoreAnswer"), dict):
        return score_val(ans["scoreAnswer"])
    return None


def choice_val(ans) -> tuple[str, float | None, dict]:
    if not isinstance(ans, dict):
        return "", None, {}
    if isinstance(ans.get("choiceAnswer"), dict):
        ans = ans["choiceAnswer"]
    ch = str(ans.get("choice") or ans.get("selectedOption") or ans.get("value") or "")
    conf = ans.get("confidence")
    probs = ans.get("probabilities") or ans.get("distribution") or {}
    probs = {str(k): float(v) for k, v in probs.items() if _is_num(v)} if isinstance(probs, dict) else {}
    return ch, (float(conf) if _is_num(conf) else None), probs


def _clamp(v, lo: float, hi: float) -> float | None:
    if not _is_num(v):
        return None
    return round(max(lo, min(hi, float(v))), 2)


def parse_radar(resp: dict) -> dict:
    """H2 응답 → 레이더 요약. 축 확률이 하나도 없으면 실패로 본다."""
    ans = extract_answers(resp)
    probs = {k: _clamp(noul_prob(ans.get(k)), 0.0, 1.0) for k in NOUL_AXES}
    ranked = sorted(((p, k) for k, p in probs.items() if p is not None), key=lambda t: (-t[0], t[1]))
    if not ranked:
        raise ValueError("empty_answers")
    risk, _, _ = choice_val(ans.get("c_primary_risk"))
    return {
        "primary_risk": risk if risk in PRIMARY_RISKS else "unknown",
        "contradiction_severity": _clamp(score_val(ans.get("s_contradiction_severity")), 0.0, 4.0),
        "agent_readiness": _clamp(score_val(ans.get("s_agent_readiness")), 0.0, 4.0),
        "testability": _clamp(score_val(ans.get("s_testability")), 0.0, 4.0),
        "top3_axes": [{"key": k, "p": p} for p, k in ranked[:3]],
    }


def parse_verdict(ans: dict, fid: int) -> dict:
    """H3 응답에서 지적 1건의 판정. 화이트리스트 밖 verdict 는 unknown."""
    verdict, conf, vprobs = choice_val(ans.get(f"f{fid}__verdict"))
    if verdict not in VERDICTS:
        verdict = "unknown"

    def p_of(name):
        if name in vprobs:
            return _clamp(vprobs[name], 0.0, 1.0)
        if verdict == name and conf is not None:
            return _clamp(conf, 0.0, 1.0)
        return None

    return {
        "verdict": verdict,
        "p_blk": p_of("confirm_blocking"),
        "p_rej": p_of("reject_fp"),
        "p_grounded": _clamp(noul_prob(ans.get(f"f{fid}__grounded")), 0.0, 1.0),
        "p_false_alarm": _clamp(noul_prob(ans.get(f"f{fid}__false_alarm_rule")), 0.0, 1.0),
        "agent_impact": _clamp(score_val(ans.get(f"f{fid}__agent_impact")), 0.0, 4.0),
    }


# ---- Arm C Focus Lens ------------------------------------------------------------
def _fmt(v) -> str:
    return f"{float(v):.2f}" if v is not None else "n/a"


def build_focus_lens(radar: dict) -> str:
    """Step 2 `TP-Block 100%` 실측 템플릿 원문. 열거값·수치·고정 설명만 넣는다."""
    risk = radar.get("primary_risk")
    risk = risk if risk in PRIMARY_RISKS else "unknown"
    lines = [
        "## Pre-Review Risk Radar (Decision-2 Focus Lens)",
        (f"Pre-review classification summary: primary_risk=`{risk}`, "
         f"contradiction_severity={_fmt(_clamp(radar.get('contradiction_severity'), 0.0, 4.0))}/4.0, "
         f"agent_readiness={_fmt(_clamp(radar.get('agent_readiness'), 0.0, 4.0))}/4.0, "
         f"testability={_fmt(_clamp(radar.get('testability'), 0.0, 4.0))}/4.0."),
        "Highest-probability risk axes detected for this PR (prioritize verifying these with direct textual evidence):",
    ]
    n = 0
    for ax in radar.get("top3_axes") or []:
        key = ax.get("key") if isinstance(ax, dict) else None
        if key not in AXIS_DESC_KO:
            continue
        n += 1
        lines.append(f"{n}. [{key} · p={_fmt(_clamp(ax.get('p'), 0.0, 1.0))}] {AXIS_DESC_KO[key]}")
        if n == 3:
            break
    lines.append(
        "Use these signals ONLY as investigation leads — do NOT force findings if no direct textual evidence "
        "exists, and still check other severe contradictions outside these 3 axes. Strictly obey all "
        "Anti-over-inference rules and the ceiling."
    )
    return "\n".join(lines) + "\n"


def read_template(prompts_dir: str, template_name: str) -> str | None:
    name = str(template_name or "")
    if not name or os.path.basename(name) != name:
        return None
    try:
        with open(os.path.join(prompts_dir, name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def inject_lens(prompt: str, template_text: str | None, prompt_max, prompt_sf, lens_block: str) -> tuple[str, bool]:
    """템플릿 꼬리(`Finding rules:`부터 끝)가 프롬프트 끝과 정확히 같을 때만 그 앞에 렌즈를 넣는다.

    PR 본문·diff 안의 "Finding rules:" 문자열에 속지 않도록 위치는 꼬리 일치로만 정한다.
    일치하지 않으면 아무것도 붙이지 않는다(JSON-only 출력 계약 보호)."""
    if not isinstance(template_text, str) or template_text.count(ANCHOR) != 1:
        return prompt, False
    tail = template_text[template_text.index(ANCHOR):]
    expected_tail = tail.replace("{MAX_FINDINGS}", str(prompt_max)).replace("{MAX_SHOULD_FIX}", str(prompt_sf))
    if not prompt.endswith(expected_tail):
        return prompt, False
    return prompt[:-len(expected_tail)] + "\n\n" + lens_block + expected_tail, True
