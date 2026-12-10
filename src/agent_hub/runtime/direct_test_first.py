"""Stage explicitly requested test-first maintenance against user-owned source."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import PurePosixPath

from agent_hub.workspace_maintenance_contract import _v2_intent_text

_ORDER = re.compile(
    r"测试先行|先(?:行)?[^。；，\n]{0,32}(?:编写|写成|写好|写|添加|增加|运行|执行)[^。；，\n]{0,24}测试"
    r"|先(?:跑|运行|执行)[^。；，\n]{0,16}测试"
    r"|\btests?[- ]first\b|\bfirst[, ]+(?:write|add|run)\b[^.\n]{0,80}\btests?\b"
    r"|\b(?:write|add|run)\b[^.\n]{0,64}\btests?\s+(?:first|before)\b"
    r"|(?:保留|保持)[^。；，\n]{0,12}(?:原实现|原始实现|原有实现)[^。；\n]{0,32}(?:验证|测试|project\.verify)"
    r"|\b(?:test|verify|run\s+(?:the\s+)?tests?\s+(?:against|on))\s+(?:the\s+)?(?:original|unmodified)\s+implementation\b",
    re.IGNORECASE,
)
_WRITE_TESTS = re.compile(
    r"测试先行|(?:编写|写成|写好|写|添加|增加|新增|补充)[^。；，\n]{0,24}测试"
    r"|\b(?:write|add|create|extend)\b[^.\n]{0,60}\btests?\b|\btest-first\b",
    re.IGNORECASE,
)
_PRESERVE = re.compile(
    r"(?:保留|保持)[^。；，\n]{0,12}(?:原|现有)|\b(?:original|unmodified|existing)\s+(?:source|implementation|project)\b",
    re.IGNORECASE,
)
_EXISTING_SUITE = re.compile(
    r"(?:先|首先)(?:跑|运行|执行)[^，。；\n]{0,16}(?:测试|套件)"
    r"|\b(?:first[, ]+run\b[^.\n]{0,50}(?:tests?|suite)|run\b[^.\n]{0,50}(?:tests?|suite)\s+first)\b",
    re.IGNORECASE,
)
_TEST_NAME = re.compile(
    r"(?:^test_.+\.py$|_test\.(?:go|py|rb)$|(?:\.test|\.spec)\.[cm]?[jt]sx?$|(?:Test|Tests|Spec)\.(?:java|kt|cs)$)"
)
_TEST_EXTENSIONS = {
    ".py",
    ".rb",
    ".go",
    ".java",
    ".kt",
    ".cs",
    ".rs",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".cjs",
    ".mjs",
    ".cts",
    ".mts",
}


def split_request(request: str) -> tuple[str, dict[str, str]]:
    """Only a top-level, trailing user file map may seed missing original files."""
    for match in re.finditer(r"(?m)^(?:```(?:json)?\s*\n)?[ \t]*(?=\{)", request):
        start = match.end()
        try:
            files, end = json.JSONDecoder().raw_decode(request, start)
        except (ValueError, RecursionError):
            continue
        if (
            request[end:].strip() in {"", "```"}
            and isinstance(files, dict)
            and files
            and all(isinstance(content, str) for content in files.values())
        ):
            return request[: match.start()], files
    return request, {}


def requested(request: str) -> bool:
    intent, _ = split_request(request)
    intent = _v2_intent_text(intent)
    for clause in re.split(r"[。；;\n]", intent):
        for match in _ORDER.finditer(clause):
            if not re.search(
                r"(?:不必|不需要|无需|不要|跳过|do not|don't|skip|without)\s*(?:use\s+)?$",
                clause[: match.start()],
                re.IGNORECASE,
            ):
                return True
    return False


def needs_new_tests(request: str) -> bool:
    intent, _ = split_request(request)
    intent = _v2_intent_text(intent)
    write = _WRITE_TESTS.search(intent)
    existing = _EXISTING_SUITE.search(intent)
    return write is not None and (existing is None or write.start() < existing.start())


def needs_original(request: str) -> bool:
    intent, _ = split_request(request)
    return bool(_PRESERVE.search(intent)) or not needs_new_tests(request)


def requests_followup_change(request: str) -> bool:
    intent, _ = split_request(request)
    return bool(
        re.search(
            r"(?:再|然后|随后)(?:实现|开发|新增|添加|扩展)|\b(?:then|afterwards)\s+(?:implement|develop|add|extend)\b",
            _v2_intent_text(intent),
            re.IGNORECASE,
        )
    )


def is_test(path: str) -> bool:
    file = PurePosixPath(path)
    return bool(
        _TEST_NAME.search(file.name)
        or (
            file.suffix.lower() in _TEST_EXTENSIONS
            and any(
                part.lower() in {"test", "tests", "__tests__", "spec"} for part in file.parts[:-1]
            )
        )
    )


def is_document(path: str) -> bool:
    file = PurePosixPath(path)
    return file.suffix.lower() == ".md" or file.name == "ACCEPTANCE.json"


def verification_control(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    return (
        name
        in {
            "package.json",
            "package-lock.json",
            "pyproject.toml",
            "pytest.ini",
            "tox.ini",
            "setup.cfg",
            "conftest.py",
            "makefile",
            "cargo.toml",
            "go.mod",
            "pom.xml",
        }
        or ".config." in name
        or name.endswith(".lock")
    )


def stage_baseline(
    files: Mapping[str, str], *, original: Mapping[str, str], write_tests: bool
) -> dict[str, str]:
    scaffold = write_tests and all(is_document(path) for path in original)
    staged = {}
    for path, body in files.items():
        if verification_control(path):
            if scaffold:
                staged[path] = body
        elif is_document(path) or (write_tests and is_test(path)):
            staged[path] = body
    return staged


def digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def inventory(result: Mapping[str, object]) -> dict[str, str]:
    rows = result.get("workspace_files")
    if result.get("truncated") is not False or not isinstance(rows, (list, tuple)):
        raise ValueError("original workspace inventory unavailable")
    files: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError("invalid original workspace inventory")
        path, sha = row.get("path"), row.get("sha256")
        if (
            not isinstance(path, str)
            or path in files
            or not isinstance(sha, str)
            or not re.fullmatch("[a-f0-9]{64}", sha)
        ):
            raise ValueError("invalid original workspace inventory")
        if path != "DELIVERY_MANIFEST.json":
            files[path] = sha
    return files
