"""The CloudFormation template of the ECS stack: what the bill needs to be read per service."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

TEMPLATE = Path(__file__).resolve().parents[2] / "deploy/autopilot/aws/autopilot-ecs.yml"


class _Loader(yaml.SafeLoader):
    """CloudFormation's short forms (!Ref, !Sub, !GetAtt, ...) read as their long form, enough to look at properties."""


def _short(loader: _Loader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}  # type: ignore[arg-type]


_Loader.add_multi_constructor("!", _short)


def _service() -> dict[str, Any]:
    resources = yaml.load(TEMPLATE.read_text(), Loader=_Loader)["Resources"]  # noqa: S506 - our own template, safe loader
    [service] = [r for r in resources.values() if r["Type"] == "AWS::ECS::Service"]
    return service["Properties"]


def test_the_tasks_carry_tags_the_bill_can_be_read_by() -> None:
    """CloudFormation does not put its system tags (the stack name) on an ECS service, so the service is tagged itself
    and its tasks inherit the tags: without them the biggest line of the cost (Fargate) is not told from the account."""
    properties = _service()
    assert properties["PropagateTags"] == "SERVICE" and properties["EnableECSManagedTags"] is True
    tags = {tag["Key"]: tag["Value"] for tag in properties["Tags"]}
    assert tags["Project"] == "osac-ci-autopilot"
    assert tags["Name"] == {"Ref": "AWS::StackName"}, "`Name` is the cost allocation tag that is active in the account"


def _roles() -> dict[str, dict[str, Any]]:
    resources = yaml.load(TEMPLATE.read_text(), Loader=_Loader)["Resources"]  # noqa: S506 - our own template
    return {name: r["Properties"] for name, r in resources.items() if r["Type"] == "AWS::IAM::Role"}


def _actions(role: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for policy in role.get("Policies") or []:
        for statement in policy["PolicyDocument"]["Statement"]:
            actions = statement["Action"]
            found |= {actions} if isinstance(actions, str) else set(actions)
    return found


def test_the_code_may_read_the_cost_and_nothing_that_is_a_secret() -> None:
    """The cost is read by the task role (the role of the code); the secrets only by the execution role, so reading the
    cost does not give the code the secrets. Cost Explorer takes no resource, so the permission is one read action."""
    roles = _roles()
    assert "ce:GetCostAndUsage" in _actions(roles["TaskRole"])
    assert "ce:GetCostAndUsage" not in _actions(roles["ExecutionRole"])
    assert not any(a.startswith("secretsmanager:") for a in _actions(roles["TaskRole"])), (
        "the code reads no secret itself"
    )
    cost = [p for p in roles["TaskRole"]["Policies"] if p["PolicyName"] == "read-the-cost"]
    assert len(cost) == 1
    [statement] = cost[0]["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow" and statement["Action"] == "ce:GetCostAndUsage", (
        "one read action, nothing wider"
    )


def test_the_code_may_describe_its_own_service_and_knows_its_name() -> None:
    """For the capacity numbers: one read action, on this service alone, with the names the permission is for."""
    [policy] = [p for p in _roles()["TaskRole"]["Policies"] if p["PolicyName"] == "read-the-service"]
    [statement] = policy["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow" and statement["Action"] == "ecs:DescribeServices"
    resources = yaml.load(TEMPLATE.read_text(), Loader=_Loader)["Resources"]  # noqa: S506 - our own template
    name = resources["Service"]["Properties"]["ServiceName"]
    assert statement["Resource"] == {
        "Sub": f"arn:${{AWS::Partition}}:ecs:${{AWS::Region}}:${{AWS::AccountId}}:service/${{Cluster}}/{name}"
    }, "this service, not every service of the account"
    containers = resources["TaskDefinition"]["Properties"]["ContainerDefinitions"]
    [ours] = [c for c in containers if c["Name"] == "autopilot"]
    environment = {e["Name"]: e["Value"] for e in ours["Environment"]}
    assert environment["AUTOPILOT_ECS_SERVICE"] == name
    assert environment["AUTOPILOT_ECS_CLUSTER"] == {"Ref": "Cluster"}
