"""Warn when a pull request adds a Lambda function or ECS service without its full setup.

Usage: service_readiness.py <base checkout> <head checkout>
It reads Terraform source, not a plan. Anything it can't resolve passes, and the nightly live check covers it.
"""

import os
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

HEADER = re.compile(
    r'^[ \t]*(?:(resource|data)[ \t]+"([\w-]+)"[ \t]+"([\w-]+)"|(module)[ \t]+"([\w-]+)"|(locals|moved))[ \t]*\{',
    re.MULTILINE,
)
REFERENCE = re.compile(r"\b(?:(data)\.)?((?:aws_\w+|local|module)\.[\w-]+)")
SKIPPED = re.compile(r'"(?:\\.|[^"\\])*"|#[^\n]*|//[^\n]*|/\*.*?\*/|<<[-~]?(\w+)\n.*?\n[ \t]*\1\b', re.DOTALL)
COMMENT = re.compile(r'("(?:\\.|[^"\\\n])*")|#[^\n]*|(?<!:)//[^\n]*')
# Names too common to tie an alarm to one workload.
GENERIC_NAME = re.compile(r'"?(?:\$\{)?(?:var\.name|each\.(?:key|value)[\w.]*)\}?"?$')
SHARED_GROUP = re.compile(
    r'(?:\bname\s*=\s*|\bvalues\s*=\s*\[\s*)'
    r'(?:"(?:development|production|default)"|(?:var|local)\.env(?:ironment)?\b)'
)
ECS_MODULE = re.compile(r'source\s*=\s*"[^"]*//modules/ecs/service\b')
LAMBDA_MODULE = re.compile(r'source\s*=\s*"[^"]*(?:terraform//modules/lambda|terraform-modules(?:\.git)?//lambda/)')


@dataclass(frozen=True)
class Block:
    folder: str
    address: str
    path: str
    line: int
    body: str

    @property
    def kind(self) -> str:
        """Say whether this block runs code: lambda, ecs, or neither."""
        if self.address.startswith("aws_lambda_function.") or (
            self.address.startswith("module.") and LAMBDA_MODULE.search(self.body)
        ):
            return "lambda"
        if self.address.startswith("aws_ecs_service.") or (
            self.address.startswith("module.") and ECS_MODULE.search(self.body)
        ):
            return "ecs"
        return ""


def _block_end(text: str, start: int) -> int:
    """Return the index after the brace that closes the block opened just before start."""
    depth, position = 1, start
    while depth and position < len(text):
        skipped = SKIPPED.match(text, position)
        if skipped:
            position = skipped.end()
            continue
        depth += {"{": 1, "}": -1}.get(text[position], 0)
        position += 1
    return position


def read_blocks(root: Path) -> list[Block]:
    blocks = []
    for path in sorted(root.rglob("*.tf")):
        if ".terraform" in path.parts or path.is_symlink() or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        relative = path.relative_to(root)
        for header in HEADER.finditer(text):
            kind, resource, name, module, module_name, other = header.groups()
            body = COMMENT.sub(lambda m: m.group(1) or "", text[header.end() : _block_end(text, header.end()) - 1])
            address = f"{resource}.{name}" if resource else f"{module}.{module_name}" if module else other
            blocks.append(
                Block(
                    folder=str(relative.parent),
                    address=f"data.{address}" if kind == "data" else address,
                    path=str(relative),
                    line=text.count("\n", 0, header.start(4) if module else header.start()) + 1,
                    body=body,
                )
            )
    return blocks


def added_workloads(base: list[Block], head: list[Block]) -> list[Block]:
    """List the workloads that only head has, leaving out the ones it renames or moves."""
    existing = {(b.folder, b.address) for b in base}
    spare = Counter(b.address for b in base if b.kind)
    spare.subtract(Counter(b.address for b in head if (b.folder, b.address) in existing and b.kind))
    renamed = {
        (b.folder, match.group(1))
        for b in head
        if b.address == "moved" and (match := re.search(r"\bto\s*=\s*((?:aws_\w+|module)\.[\w-]+)", b.body))
    }
    added = []
    for block in head:
        if not block.kind or {(block.folder, block.address)} & (existing | renamed):
            continue
        if spare[block.address] > 0:
            spare[block.address] -= 1
        elif "preview" not in f"{block.path} {block.address}" and "//modules/preview/" not in block.body:
            added.append(block)
    return added


class Folder:
    """One Terraform folder, with references followed through locals."""

    def __init__(self, blocks: list[Block]) -> None:
        self.blocks = {b.address: b for b in blocks if b.address not in ("locals", "moved")}
        self.locals: dict[str, str] = {}
        for block in blocks:
            if block.address == "locals":
                self.locals.update(self._local_values(block.body))

    @staticmethod
    def _local_values(body: str) -> dict[str, str]:
        values, position = {}, 0
        while match := re.compile(r"\s*([\w-]+)\s*=(?!=)").search(body, position):
            end, depth = match.end(), 0
            while end < len(body) and (depth or body[end] != "\n"):
                skipped = SKIPPED.match(body, end)
                if skipped:
                    end = skipped.end()
                    continue
                depth += {"{": 1, "[": 1, "(": 1, "}": -1, "]": -1, ")": -1}.get(body[end], 0)
                end += 1
            values[f"local.{match.group(1)}"] = body[match.end() : end].strip()
            position = end
        return values

    def references(self, text: str, through: bool = False) -> set[str]:
        """List what an expression refers to. With through, also what those blocks refer to."""
        found: set[str] = set()
        queue = [text]
        while queue:
            for data, name in REFERENCE.findall(queue.pop()):
                address = f"data.{name}" if data else name
                if address in found:
                    continue
                found.add(address)
                if address in self.locals:
                    queue.append(self.locals[address])
                elif through and address in self.blocks:
                    queue.append(self.blocks[address].body)
        return found

    def of_type(self, *types: str) -> list[Block]:
        return [b for b in self.blocks.values() if b.address.split(".")[0] in types]


def _attribute(body: str, name: str) -> str:
    match = re.search(rf"^\s*{name}\s*=\s*(.+)$", body, re.MULTILINE)
    return match.group(1).strip() if match else ""


def _points_at(block: Block, workload: Block, targets: set[str], name: str, folder: Folder) -> bool:
    """Say whether a block names the workload, by reference or by the same name expression."""
    if folder.references(block.body) & targets:
        return True
    if GENERIC_NAME.match(name):
        loop = _attribute(workload.body, "for_each")
        return bool(loop) and _attribute(block.body, "for_each") == loop
    return bool(name) and name.strip('"') in block.body


def missing_setup(workload: Block, folder: Folder) -> list[str]:
    body = workload.body
    linked = folder.references(body, through=workload.kind == "ecs")
    name = _attribute(body, "function_name") or _attribute(body, "name")
    queues = {a for a in folder.references(body) if a.startswith("aws_sqs_queue.")}
    consumers = [
        b for b in folder.of_type("aws_lambda_event_source_mapping", "aws_lambda_function_event_invoke_config")
        if workload.address in folder.references(b.body)
    ]
    for consumer in consumers:
        queues |= {a for a in folder.references(consumer.body, through=True) if a.startswith("aws_sqs_queue.")}

    missing = []
    alarms = folder.of_type("aws_cloudwatch_metric_alarm")
    if not any(_points_at(a, workload, {workload.address} | queues, name, folder) for a in alarms):
        missing.append("a failure alarm (aws_cloudwatch_metric_alarm on its errors or its dead-letter queue)")

    if workload.address.startswith("module.") and workload.kind == "ecs":
        if not re.search(r"\benable_deployment_circuit_breaker\s*=\s*true", body):
            missing.append("automatic rollback (enable_deployment_circuit_breaker = true)")
        if "security_groups" not in body and not re.search(r"\begress_rules\s*=", body):
            missing.append("its own security group with narrow outbound rules (security_groups or egress_rules)")
        return missing

    log_groups = [b for b in folder.of_type("aws_cloudwatch_log_group") if "retention_in_days" in b.body]
    if not any(g.address in linked or _points_at(g, workload, {workload.address}, name, folder) for g in log_groups):
        missing.append("log expiry (aws_cloudwatch_log_group with retention_in_days)")

    if workload.address.startswith("aws_ecs_service."):
        breaker = re.search(r"deployment_circuit_breaker\s*\{([^}]*)\}", body)
        if not breaker or not re.search(r"\brollback\s*=\s*true", breaker.group(1)):
            missing.append("automatic rollback (deployment_circuit_breaker with rollback = true)")

    if workload.address.startswith("aws_lambda_function."):
        roles = {
            a for a in folder.references(_attribute(body, "role"), through=False) if a.startswith("aws_iam_role.")
        } & folder.blocks.keys()
        others = [b for b in folder.of_type("aws_lambda_function") if b is not workload]
        if any("permissions_boundary" not in folder.blocks[r].body for r in roles):
            missing.append("a permissions boundary on its role (WorkloadBoundary)")
        if any(roles & folder.references(_attribute(b.body, "role")) for b in others):
            missing.append("its own role (another function uses this one)")

    groups = {a for a in linked if a.startswith("data.aws_security_group.")} & folder.blocks.keys()
    if any(SHARED_GROUP.search(folder.blocks[g].body) for g in groups):
        missing.append("its own security group (it uses the shared development or production group)")
    return missing


def main(base_root: str, head_root: str) -> int:
    base, head = read_blocks(Path(base_root)), read_blocks(Path(head_root))
    lines = []
    for workload in added_workloads(base, head):
        folder = Folder([b for b in head if b.folder == workload.folder])
        missing = missing_setup(workload, folder)
        # Paths come from the pull request, so keep them from ending the workflow command.
        path = re.sub(r"[^\w./-]", "_", workload.path)
        if missing:
            print(
                f"::warning file={path},line={workload.line},title=New service without full setup::"
                f"{workload.address} is missing {'; '.join(missing)}."
            )
        lines.append(f"- `{workload.address}` in `{path}`: " + ("missing " + "; ".join(missing) if missing else "complete"))
    if lines:
        lines += [
            "",
            "Also list each one in TravelNest/secops `infra/automation/estate.d/<repo>.yaml`, so @secops watches it.",
        ]
    else:
        lines = ["No new Lambda functions or ECS services."]
    print("\n".join(lines))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write("### Setup of new services\n\n" + "\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
