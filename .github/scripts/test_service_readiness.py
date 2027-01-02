import contextlib
import io
import tempfile
import textwrap
import unittest
from pathlib import Path

from service_readiness import main

FUNCTION = """
locals {
  name = "calendar-${var.environment}"
  role = length(aws_iam_role.calendar) > 0 ? aws_iam_role.calendar.arn : null
}
resource "aws_lambda_function" "calendar" {
  function_name = local.name
  role          = local.role
  dead_letter_config { target_arn = aws_sqs_queue.failures.arn }
  vpc_config { security_group_ids = [data.aws_security_group.lambda.id] }
}
"""
READY = """
resource "aws_iam_role" "calendar" {
  permissions_boundary = var.boundary
  assume_role_policy   = <<EOF
{ "unbalanced": "{" }
EOF
}
data "aws_security_group" "lambda" { name = "calendar-lambda-${var.environment}" }
resource "aws_cloudwatch_log_group" "calendar" {
  name              = "/aws/lambda/${aws_lambda_function.calendar.function_name}"
  retention_in_days = 30
}
resource "aws_cloudwatch_metric_alarm" "failures" {
  dimensions = { QueueName = aws_sqs_queue.failures.name }
}
"""
BARE = """
resource "aws_iam_role" "calendar" {
  name = "calendar" # no permissions_boundary
}
data "aws_security_group" "lambda" {
  name = var.environment
}
resource "aws_lambda_function" "other" { role = aws_iam_role.calendar.arn }
"""


class ServiceReadinessTest(unittest.TestCase):
    def check(self, head: dict[str, str], base: dict[str, str] | None = None) -> str:
        with tempfile.TemporaryDirectory() as folder:
            for side, files in (("base", base or {}), ("head", head)):
                for name, text in files.items():
                    path = Path(folder, side, name)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(textwrap.dedent(text))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(f"{folder}/base", f"{folder}/head"), 0)
            return output.getvalue()

    def test_a_complete_function_has_no_warning(self):
        output = self.check({"infra/main.tf": FUNCTION + READY})
        self.assertNotIn("::warning", output)
        self.assertIn("complete", output)

    def test_each_missing_part_is_named(self):
        output = self.check({"infra/main.tf": FUNCTION + BARE})
        self.assertIn("::warning file=infra/main.tf,line=6,", output)
        for part in ("failure alarm", "log expiry", "permissions boundary", "its own role", "its own security group"):
            self.assertIn(part, output)

    def test_existing_moved_and_renamed_functions_are_left_alone(self):
        base = {"infra/main.tf": FUNCTION}
        moved = FUNCTION.replace('"calendar" {', '"renamed" {') + """
            moved {
              from = aws_lambda_function.calendar
              to   = aws_lambda_function.renamed
            }
            """
        for head in ({"infra/main.tf": FUNCTION}, {"deploy/main.tf": FUNCTION}, {"infra/main.tf": moved}):
            self.assertIn("No new Lambda functions", self.check(head, base))

    def test_an_alarm_on_another_function_does_not_count(self):
        alarm = 'resource "aws_cloudwatch_metric_alarm" "x" { dimensions = { FunctionName = "other" } }'
        self.assertIn("failure alarm", self.check({"main.tf": FUNCTION + alarm}))

    def test_an_alarm_that_shares_only_a_loop_key_does_not_count(self):
        loop = "for_each = local.functions\n  "
        function = FUNCTION.replace("function_name = local.name", loop + "function_name = each.key")
        alarm = 'resource "aws_cloudwatch_metric_alarm" "x" {\n  %salarm_name = each.key\n}'
        self.assertIn("failure alarm", self.check({"main.tf": function + alarm % ""}))
        self.assertNotIn("failure alarm", self.check({"main.tf": function + alarm % loop}))

    def test_an_ecs_module_needs_rollback_and_narrow_egress(self):
        service = """
            module "service" {
              source = "git@github.com:TravelNest/terraform//modules/ecs/service?ref=v1"
              %s
            }
            resource "aws_cloudwatch_metric_alarm" "errors" { dimensions = { ServiceName = module.service.name } }
            """
        self.assertIn("automatic rollback", self.check({"main.tf": service % ""}))
        done = "enable_deployment_circuit_breaker = true\n egress_rules = []"
        self.assertNotIn("::warning", self.check({"main.tf": service % done}))

    def test_a_file_name_cannot_end_the_workflow_command(self):
        output = self.check({"a::error::b.tf": FUNCTION})
        self.assertNotIn("::error::", output)


if __name__ == "__main__":
    unittest.main()
