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


# --- one writer, a place for the history, a log that stays, and sizes Fargate accepts ---------------------------


def _template() -> dict[str, Any]:
    return yaml.load(TEMPLATE.read_text(), Loader=_Loader)  # type: ignore[no-any-return]  # noqa: S506 - our own template


def test_a_deploy_stops_the_old_task_before_it_starts_the_new_one() -> None:
    """Two tasks running at once would both act on every pull request: there is no leader lease yet."""
    configuration = _service()["DeploymentConfiguration"]
    assert (configuration["MinimumHealthyPercent"], configuration["MaximumPercent"]) == (0, 100)
    assert configuration["DeploymentCircuitBreaker"] == {"Enable": True, "Rollback": True}


def test_the_tasks_run_only_in_the_subnets_that_have_a_mount_target_of_the_history() -> None:
    template = _template()
    targets = [
        r["Properties"]["SubnetId"] for r in template["Resources"].values() if r["Type"] == "AWS::EFS::MountTarget"
    ]
    assert len(targets) == 2
    network = _service()["NetworkConfiguration"]["AwsvpcConfiguration"]
    assert network["Subnets"] == targets, "a task in a third zone could not mount the history and would not start"


def test_the_log_group_is_kept_when_the_stack_is_deleted() -> None:
    groups = [r for r in _template()["Resources"].values() if r["Type"] == "AWS::Logs::LogGroup"]
    [group] = groups
    assert group["DeletionPolicy"] == "Retain" and group["UpdateReplacePolicy"] == "Retain"


def _holds(node: Any, values: dict[str, str]) -> bool:
    """CloudFormation's rule functions, enough to evaluate the size rule."""
    ((function, argument),) = node.items()
    match function:
        case "Or":
            return any(_holds(item, values) for item in argument)
        case "And":
            return all(_holds(item, values) for item in argument)
        case "Equals":
            return _value(argument[0], values) == _value(argument[1], values)
        case "Contains":
            return _value(argument[1], values) in argument[0]
    raise AssertionError(f"unexpected function {function}")


def _value(node: Any, values: dict[str, str]) -> Any:
    return values[node["Ref"]] if isinstance(node, dict) else node


def test_only_the_cpu_and_memory_pairs_fargate_accepts_pass_the_size_rule() -> None:
    template = _template()
    assertion = template["Rules"]["CpuMemoryPair"]["Assertions"][0]["Assert"]
    cpus = template["Parameters"]["Cpu"]["AllowedValues"]
    memories = template["Parameters"]["Memory"]["AllowedValues"]
    fargate = {("256", "512"), ("256", "1024"), ("256", "2048"), ("512", "1024"), ("512", "2048"), ("1024", "2048")}
    passing = {(c, m) for c in cpus for m in memories if _holds(assertion, {"Cpu": c, "Memory": m})}
    assert passing == fargate
    defaults = (template["Parameters"]["Cpu"]["Default"], template["Parameters"]["Memory"]["Default"])
    assert defaults in passing, "the defaults are a pair that is accepted"
