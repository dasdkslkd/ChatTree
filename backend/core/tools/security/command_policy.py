from __future__ import annotations

import os
import re
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Literal, Optional


CommandBehavior = Literal["allow", "ask", "deny"]


# Recognize simple PowerShell statements without evaluating model-supplied code.
_POWERSHELL_TOKEN = re.compile(
    r"""(?m:@(?P<quote>['"])[ \t]*\r?\n[\s\S]*?^(?P=quote)@)|@['"]"""
    r"""|'(?:[^']|'')*'|"(?:[^"]|"")*"|<\#|\r\n"""
    r"""|[\r\n;=(){}\[\]&|<>"'#]|[^\s;=(){}\[\]&|<>"'#]+"""
)
_POWERSHELL_VARIABLE = re.compile(r"\$(\w+)")


def without_windows_launch_paths(command: str) -> str:
    """Mask installed executables used to launch processes, not as file operands."""
    if os.name != "nt" or ".exe" not in command.lower():
        return command
    if re.search(r"""[`\x00\u2018-\u201f]|--%|\$\(""", command):
        return command

    tokens = list(_POWERSHELL_TOKEN.finditer(command))
    statement_starts = []
    top_level = set()
    closing = []
    at_start = True
    separators = {";", "\n", "\r", "\r\n"}
    for index, token in enumerate(tokens):
        value = token[0]
        if value in {"#", "<#", "'", '"', "@'", '@"'}:
            return command
        if not closing:
            top_level.add(index)
        if not closing and value in separators:
            at_start = True
        elif at_start:
            statement_starts.append(index)
            at_start = False
        if value in {"(", "[", "{"}:
            closing.append({"(": ")", "[": "]", "{": "}"}[value])
        elif value in {")", "]", "}"} and (not closing or closing.pop() != value):
            return command
    if closing or not statement_starts:
        return command

    launch_operands = []
    for index in statement_starts:
        head = tokens[index][0]
        # A process launch may be a statement or the right-hand side of an assignment.
        assigned = _POWERSHELL_VARIABLE.fullmatch(head) and index + 1 < len(tokens) and tokens[index + 1][0] == "="
        head_index = index + (2 if assigned else 0)
        if head_index >= len(tokens):
            continue
        head = tokens[head_index][0]
        if head.casefold() in {"start-process", r"microsoft.powershell.management\start-process"}:
            file_operands = []
            for offset in range(head_index + 1, len(tokens)):
                if offset not in top_level:
                    continue
                value = tokens[offset][0]
                if value in separators or value in {"|", "&", "<", ">"}:
                    break
                if value.casefold() == "-filepath":
                    file_operands.append(offset + 1)
            if len(file_operands) != 1:
                continue
            operand_index = file_operands[0]
        elif head == "&":
            operand_index = head_index + 1
        elif not assigned and not head.startswith(("'", '"', "$")):
            operand_index = head_index
        else:
            continue
        if operand_index < len(tokens):
            operand = tokens[operand_index]
            if operand.end() == len(command) or command[operand.end()].isspace() or command[operand.end()] == ";":
                launch_operands.append(operand)

    candidates = list(launch_operands)
    first = statement_starts[0]
    if len(tokens) > first + 3 and (variable := _POWERSHELL_VARIABLE.fullmatch(tokens[first][0])):
        equals, literal, end = tokens[first + 1:first + 4]
        if equals[0] == "=" and literal[0].startswith(("'", '"')) and end[0] in separators:
            name = variable[1]
            launches = {token.start() for token in launch_operands if token[0].casefold() == variable[0].casefold()}
            # Match variable syntax, not incidental words in arguments such as profile names.
            reference = re.compile(rf"(?:[$@]\{{?(?:\w+:)?|variable:){re.escape(name)}(?!\w)", re.IGNORECASE)
            if launches and not any(
                token.start() not in launches
                and (reference.search(token[0]) or token[0].strip("'\"").casefold() == name.casefold())
                for token in tokens[first + 3:]
            ):
                candidates.append(literal)

    program_dirs = tuple(
        Path(directory).resolve()
        for key in ("ProgramFiles", "ProgramFiles(x86)")
        if (directory := os.environ.get(key))
    )
    for token in sorted(candidates, key=lambda item: item.start(), reverse=True):
        value = token[0]
        if value.startswith(("'", '"')):
            quote = value[0]
            value = value[1:-1].replace(quote * 2, quote)
            if quote == '"' and "$" in value:
                continue
        path = Path(value)
        if path.is_absolute() and path.suffix.lower() == ".exe":
            resolved = path.resolve()
            if any(root in resolved.parents for root in program_dirs) and resolved.is_file():
                start, end = token.span()
                command = command[:start] + " " * (end - start) + command[end:]
    return command


@dataclass(frozen=True)
class CommandDecision:
    behavior: CommandBehavior
    reason: str
    matched_rule: Optional["CommandRule"] = None


@dataclass(frozen=True)
class CommandRule:
    id: str
    behavior: CommandBehavior
    pattern: str
    reason: str


class CommandPolicy:
    _COMPOUND_OR_REDIRECT_RE = re.compile(r"&&|\|\||[;|<>]")
    _SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|<>]")
    _SHELL_SUBSTITUTION_RE = re.compile(r"\$\(|`")

    def __init__(self, rules: list[CommandRule]):
        self._rules = list(rules)

    @classmethod
    def default(cls) -> "CommandPolicy":
        return cls([
            CommandRule("deny-rm-rf", "deny", "rm -rf *", "destructive recursive deletion"),
            CommandRule("deny-remove-item-recursive", "deny", "Remove-Item * -Recurse*", "destructive recursive deletion"),
            CommandRule("deny-remove-item-force-recursive", "deny", "Remove-Item * -Force* -Recurse*", "destructive recursive deletion"),
            CommandRule("allow-git-status", "allow", "git status*", "read-only git status"),
            CommandRule("allow-git-diff", "allow", "git diff*", "read-only git diff"),
            CommandRule("allow-rg", "allow", "rg*", "read-only ripgrep search"),
            CommandRule("allow-pytest", "allow", "pytest*", "test command"),
            CommandRule("ask-git-commit", "ask", "git commit*", "git commit mutates repository history"),
            CommandRule("ask-npm-install", "ask", "npm install*", "dependency installation mutates project state"),
            CommandRule("ask-pip-install", "ask", "pip install*", "dependency installation mutates environment"),
        ])

    def classify(self, command: str, *, shell_id: str = "") -> CommandDecision:
        normalized = command.strip()
        if not normalized:
            return CommandDecision("deny", "empty command")

        deny = self._first_matching_rule(normalized, "deny", include_segments=True)
        if deny:
            return CommandDecision("deny", deny.reason, deny)

        if self._SHELL_SUBSTITUTION_RE.search(normalized):
            shell = f" in {shell_id}" if shell_id else ""
            return CommandDecision("ask", f"shell command substitution{shell} requires approval")

        if self._COMPOUND_OR_REDIRECT_RE.search(normalized):
            shell = f" in {shell_id}" if shell_id else ""
            return CommandDecision("ask", f"compound, piped, or redirected command{shell} requires approval")

        rule = self._first_matching_rule(normalized)
        if rule:
            return CommandDecision(rule.behavior, rule.reason, rule)

        shell = f" for {shell_id}" if shell_id else ""
        return CommandDecision("ask", f"unclassified command{shell} requires approval")

    def _first_matching_rule(
        self,
        command: str,
        behavior: Optional[CommandBehavior] = None,
        include_segments: bool = False,
    ) -> Optional[CommandRule]:
        candidates = [command]
        if include_segments:
            candidates.extend(segment.strip() for segment in self._SEGMENT_SPLIT_RE.split(command) if segment.strip())

        for rule in self._rules:
            if behavior and rule.behavior != behavior:
                continue
            if any(fnmatch(candidate, rule.pattern) for candidate in candidates):
                return rule
        return None
