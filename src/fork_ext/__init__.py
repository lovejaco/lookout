"""포크 전용 확장 루트 — [fork-only].

이 디렉터리를 통째로 지우면 코어 훅은 ImportError 로 no-op 이 되고 업스트림 동작으로 돌아간다.
여기 함수는 코어에서 호출되므로 어떤 예외도 밖으로 내보내지 않는다.
"""


def extra_ui_assets() -> tuple[str, str]:
    """대시보드에 덧붙일 포크 전용 (css, js). 실패하거나 위험한 문자열이 있으면 빈 값."""
    try:
        from .doc_decision import ui_assets
        css, js = ui_assets()
    except Exception:  # noqa: BLE001 — 포크 실패가 대시보드 HTML 조립을 막지 않는다
        return "", ""
    return (css if isinstance(css, str) else ""), (js if isinstance(js, str) else "")
