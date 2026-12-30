"""JUnit XML for `gulliver check`: one suite per target, one test case per check."""

from __future__ import annotations

import json
from typing import Any

from .lint_report import _xml_text, quoteattr


def _detail(outcome: dict[str, Any]) -> str:
    return json.dumps(outcome, default=str, sort_keys=True)


def render_junit(result: dict[str, Any]) -> str:
    results = result.get("results") if result.get("all") else [result]
    suites: list[str] = []
    total = failures = 0
    for r in results or []:
        name = str(r.get("name") or r.get("target") or "check")
        cases: list[str] = []
        suite_failures = 0
        for o in r.get("checks") or []:
            cname = str(o.get("check", "check")) + (f" on {o['column']}" if o.get("column") else "")
            detail = _detail(o)
            warned = bool(o.get("warned") or o.get("severity") == "warn" or o.get("status") == "warn")
            if o.get("passed", True) and not warned:
                cases.append(f"    <testcase classname={quoteattr(name)} name={quoteattr(cname)}/>")
            elif warned and o.get("passed", True):
                cases.append(f"    <testcase classname={quoteattr(name)} name={quoteattr(cname)}>"
                             f"<system-out>{_xml_text(detail)}</system-out></testcase>")
            else:
                suite_failures += 1
                message = str(o.get("message") or "check failed")
                cases.append(f"    <testcase classname={quoteattr(name)} name={quoteattr(cname)}>"
                             f"<failure type=\"fail\" message={quoteattr(message)}>"
                             f"{_xml_text(detail)}</failure></testcase>")
        if not cases:
            if r.get("status") in ("error", "block"):
                suite_failures += 1
                message = str(r.get("error") or r.get("status"))
                cases.append(f"    <testcase classname={quoteattr(name)} name=\"gulliver check\">"
                             f"<failure type={quoteattr(str(r.get('status')))} message={quoteattr(message)}>"
                             f"{_xml_text(message)}</failure></testcase>")
            else:
                cases.append(f"    <testcase classname={quoteattr(name)} name=\"gulliver check\"/>")
        total += len(cases)
        failures += suite_failures
        suites.append(f"  <testsuite name={quoteattr(name)} tests=\"{len(cases)}\" failures=\"{suite_failures}\" "
                      f"errors=\"0\" skipped=\"0\">\n" + "\n".join(cases) + "\n  </testsuite>")
    head = (f"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<testsuites name=\"gulliver check\" tests=\"{total}\" "
            f"failures=\"{failures}\" errors=\"0\">")
    return "\n".join([head, *suites, "</testsuites>"]) + "\n"
