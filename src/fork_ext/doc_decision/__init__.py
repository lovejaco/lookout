"""Gemini Decision 2 보조 계층 — [fork-only: doc_decision].

공개 파사드. 코어는 `hooks` 모듈의 함수만 부르고, 대시보드는 `ui_assets()` 로 별도
`<script>`/`<style>` 에셋을 받는다.
"""
import os

_DIR = os.path.dirname(os.path.abspath(__file__))

# 대시보드 HTML 에 인라인되므로 태그를 닫거나 템플릿 경계를 흔드는 문자열은 거부한다.
_FORBIDDEN_JS = ("</script", "</body", "</head")
_FORBIDDEN_CSS = ("</style", "</body", "</head")


def _read(name: str) -> str:
    with open(os.path.join(_DIR, name), encoding="utf-8") as f:
        return f.read()


def ui_assets() -> tuple[str, str]:
    """(css, js). 금지 문자열이 들어 있으면 해당 에셋만 비운다."""
    css = _read("ui.css")
    js = _read("ui.js")
    if any(tok in css.lower() for tok in _FORBIDDEN_CSS):
        css = ""
    if any(tok in js.lower() for tok in _FORBIDDEN_JS):
        js = ""
    return css, js
