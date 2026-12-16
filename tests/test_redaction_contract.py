"""Guard the public-log redaction contract for print calls."""

import ast
import pathlib
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "openhands-keepalive.py"
SENSITIVE = {
    "repository",
    "repository_name",
    "repo",
    "conversation",
    "conversation_id",
    "conversation_uuid",
    "cid",
    "title",
    "conversation_title",
}
LABELERS = {"label_repository", "label_conversation", "label_title"}


def find_violations(tree):
    violations = []

    def check(node, safe=False):
        if isinstance(node, ast.Call):
            callee = node.func
            safe = safe or (
                isinstance(callee, ast.Name) and callee.id in LABELERS
            )
            for argument in node.args:
                check(argument, safe)
            for keyword in node.keywords:
                check(keyword.value, safe)
            return
        if isinstance(node, ast.IfExp):
            check(node.body, safe)
            check(node.orelse, safe)
            return
        if isinstance(node, ast.Name):
            if node.id in SENSITIVE and not safe:
                violations.append((node.lineno, node.id))
            return
        for child in ast.iter_child_nodes(node):
            check(child, safe)

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "print"
        ):
            for argument in node.args:
                check(argument)
    return violations


class PrintRedactionTests(unittest.TestCase):
    def test_print_calls_do_not_emit_raw_identifiers(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        self.assertEqual(find_violations(tree), [])

    def test_raw_identifier_in_print_is_flagged(self):
        tree = ast.parse('print(f"repo={repository}")')
        self.assertEqual(find_violations(tree), [(1, "repository")])

    def test_labelled_identifier_in_print_is_allowed(self):
        tree = ast.parse('print(f"repo={label_repository(repository)}")')
        self.assertEqual(find_violations(tree), [])


if __name__ == "__main__":
    unittest.main()
