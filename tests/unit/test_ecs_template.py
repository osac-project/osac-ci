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
