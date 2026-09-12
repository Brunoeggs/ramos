"""The AWS deployment's security claims, as assertions over the files.

`docs/deployment-aws.md` makes a number of statements about what the production
deployment does and does not do. Every one of them is a property of a file in
`deploy/aws/`, and a property nobody checks is a property that drifts -- the
Windows deployment pass found four separate cases of a script reporting success
over a step that had not happened.

These are static checks. They cannot tell you the stack deploys; nothing here
has ever been run against AWS. What they can do is stop the four changes that
would quietly undo the design:

  - binding uvicorn to something other than loopback
  - adding an inbound rule to the application security group
  - making the database publicly accessible, unencrypted or undeletable-by-default
  - putting a secret in the file that is committed

No database, no network. ~1 s.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "aws"
DOCS = Path(__file__).resolve().parents[3] / "docs"


def read(name: str) -> str:
    path = DEPLOY / name
    if not path.is_file():
        pytest.fail(f"deploy/aws/{name} is missing; docs/deployment-aws.md refers to it")
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def template() -> dict:
    """The CloudFormation template, with intrinsics flattened to None.

    `!Ref` and friends are not plain YAML, so a bare `safe_load` raises. The
    structure is what is being asserted, not the resolved values.
    """
    yaml = pytest.importorskip(
        "yaml", reason="pyyaml is a dev-only tool and is not in the production lock"
    )

    class Loader(yaml.SafeLoader):
        pass

    Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    return yaml.load(read("infrastructure.yaml"), Loader=Loader)



@pytest.fixture(scope="module")
def referenced() -> dict:
    """The same template, with intrinsics PRESERVED rather than flattened.

    `template` above deliberately drops `!Ref`/`!GetAtt` to `None` -- the
    structure is what most of this module asserts, and forty-odd tests depend on
    that fixture. This is a second view, added rather than substituted, for the
    handful of assertions that are about *what a value points at*: a security
    group rule whose destination is the wrong group is structurally identical to
    one whose destination is right.

    Each tag becomes `{"Ref": ...}` / `{"Fn::GetAtt": ...}`, which is exactly
    CloudFormation's own long form, so `json.dumps` of a property contains the
    referenced logical id.
    """
    yaml = pytest.importorskip(
        "yaml", reason="pyyaml is a dev-only tool and is not in the production lock"
    )

    class Loader(yaml.SafeLoader):
        pass

    def keep(loader, suffix, node):
        name = "Ref" if suffix == "Ref" else f"Fn::{suffix}"
        if isinstance(node, yaml.ScalarNode):
            return {name: loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {name: loader.construct_sequence(node, deep=True)}
        return {name: loader.construct_mapping(node, deep=True)}

    Loader.add_multi_constructor("!", keep)
    return yaml.load(read("infrastructure.yaml"), Loader=Loader)


# --------------------------------------------------------------- the network


def test_the_application_security_group_has_no_inbound_rule(template: dict) -> None:
    """The primary control, and the one a well-meaning edit undoes.

    Absent rather than empty: an empty list behaves the same, but a reviewer
    reading `SecurityGroupIngress: []` cannot tell it from a rule someone
    deleted, and the next person adds one back.
    """
    sg = template["Resources"]["AppSecurityGroup"]["Properties"]
    assert "SecurityGroupIngress" not in sg, (
        "the application security group has an inbound rule. Nothing may connect "
        "to this instance -- cloudflared and the SSM agent both dial out."
    )


def test_only_the_application_security_group_may_reach_the_database(template: dict) -> None:
    ingress = template["Resources"]["DBSecurityGroup"]["Properties"]["SecurityGroupIngress"]
    assert len(ingress) == 1
    rule = ingress[0]
    assert rule["FromPort"] == rule["ToPort"] == 5432
    # Sourced from a security group, not a CIDR: it keeps being correct when the
    # instance is replaced and its address changes.
    assert "SourceSecurityGroupId" in rule
    assert "CidrIp" not in rule, "the database must not be reachable from a CIDR"


def test_no_resource_opens_anything_to_the_whole_internet_inbound() -> None:
    """`0.0.0.0/0` may appear in egress and in a route. Never in an ingress."""
    text = read("infrastructure.yaml")
    for block in re.finditer(
        r"SecurityGroupIngress:(.*?)(?=\n      [A-Z]|\Z)", text, re.S
    ):
        assert "0.0.0.0/0" not in block.group(1)
        assert "::/0" not in block.group(1)


def test_the_instance_can_resolve_dns(template: dict) -> None:
    """REGRESSION, and it would have been silent.

    Specifying SecurityGroupEgress at all REPLACES the default allow-all
    outbound rule. Queries to the VPC resolver are ordinary flows subject to
    this security group -- they are not exempt the way 169.254.169.254 is.
    Without port 53 the stack deploys cleanly and the instance cannot resolve a
    single hostname: apt, every curl in bootstrap.sh, cloudflared's connection
    to Cloudflare, and the vendor API all fail.
    """
    egress = template["Resources"]["AppSecurityGroup"]["Properties"]["SecurityGroupEgress"]
    protocols = {(r["IpProtocol"], r["FromPort"]) for r in egress}
    assert ("udp", 53) in protocols, "no DNS egress: the instance can resolve nothing"
    assert ("tcp", 53) in protocols, "DNS responses above 512 bytes fall back to TCP"


def test_the_instance_can_reach_its_own_database(referenced: dict) -> None:
    """REGRESSION, and it would have been silent in exactly the same way as DNS.

    `SecurityGroupEgress` replaces the default allow-all outbound rule. That was
    caught for port 53 in the test above and missed for 5432, so the template
    shipped a review pass with no way for the application to open a connection
    to RDS.

    Security groups are stateful, but the INITIATING direction must be permitted
    by the source group. EC2 -> RDS:5432 is outbound from the instance, so the
    app group's egress must allow it; the database group's ingress is only the
    receiving half. Both are required.

    What the omission produced: a clean CloudFormation deploy, an instance that
    boots, SSM Session Manager working, secrets fetched over 443, cloudflared
    connected on 7844 -- and every database connection hanging. Migrations,
    bootstrap, every page.

    Asserted as a PROPERTY of the security group rather than as a line in one
    list, because the rule cannot live in that list: inline, its destination
    would make the app group depend on the database group while the database
    group already depends on the app group, which is a circular dependency
    CloudFormation refuses. It is a standalone `AWS::EC2::SecurityGroupEgress`,
    and this test looks in both places so a future move between them is not a
    failure.
    """
    resources = referenced["Resources"]
    rules = list(
        resources["AppSecurityGroup"]["Properties"].get("SecurityGroupEgress", [])
    )
    app_group = {"Ref": "AppSecurityGroup"}
    for name, body in resources.items():
        if body.get("Type") != "AWS::EC2::SecurityGroupEgress":
            continue
        props = body["Properties"]
        target = props.get("GroupId")
        if target == app_group or "AppSecurityGroup" in json.dumps(target):
            rules.append(props)

    postgres = [
        r for r in rules
        if r.get("IpProtocol") == "tcp"
        and r.get("FromPort") == 5432
        and r.get("ToPort") == 5432
    ]
    assert postgres, (
        "the application security group permits no outbound TCP 5432, so the "
        "instance cannot open a connection to RDS at all. The stack will deploy "
        "cleanly and every database query will time out."
    )

    for rule in postgres:
        assert "DestinationSecurityGroupId" in rule, (
            "PostgreSQL egress must target the database security group, so it "
            "keeps being correct when the database is replaced"
        )
        assert "DBSecurityGroup" in json.dumps(rule["DestinationSecurityGroupId"]), (
            f"egress 5432 goes somewhere other than DBSecurityGroup: {rule}"
        )
        assert "CidrIp" not in rule, "PostgreSQL egress must not target a CIDR"
        assert "CidrIpv6" not in rule
        assert "0.0.0.0/0" not in json.dumps(rule), (
            "PostgreSQL egress is open to the whole internet"
        )


def test_the_database_ingress_is_unchanged_by_that_fix(referenced: dict) -> None:
    """The other half of the pair, restated here so the two move together.

    `test_only_the_application_security_group_may_reach_the_database` already
    asserts this. It is repeated deliberately: the egress fix is the moment
    somebody is most likely to "simplify" the ingress side to match, and a rule
    sourced from a CIDR would still pass every other test in this module.
    """
    ingress = referenced["Resources"]["DBSecurityGroup"]["Properties"][
        "SecurityGroupIngress"
    ]
    assert len(ingress) == 1, "the database gained an ingress rule"
    rule = ingress[0]
    assert rule["IpProtocol"] == "tcp"
    assert rule["FromPort"] == rule["ToPort"] == 5432
    assert "AppSecurityGroup" in json.dumps(rule["SourceSecurityGroupId"])
    assert "CidrIp" not in rule and "CidrIpv6" not in rule


def test_neither_security_group_references_the_other_directly(referenced: dict) -> None:
    """The constraint that decides where the egress rule lives.

    App -> DB and DB -> App at the same time is a circular dependency, and
    CloudFormation refuses the entire stack before creating anything. Only one
    of the two groups may name the other; the reverse direction has to be a
    standalone rule.

    This asserts the shape rather than trusting a comment, because the failure
    is total and arrives at deploy time.
    """
    app = json.dumps(referenced["Resources"]["AppSecurityGroup"])
    db = json.dumps(referenced["Resources"]["DBSecurityGroup"])
    references = ("DBSecurityGroup" in app, "AppSecurityGroup" in db)
    assert references != (True, True), (
        "AppSecurityGroup and DBSecurityGroup reference each other, which is a "
        "circular dependency -- the stack will fail with 'Circular dependency "
        "between resources' and create nothing"
    )


def _agent_config() -> dict:
    return json.loads((DEPLOY / "cloudwatch-agent.json").read_text(encoding="utf-8"))


def test_the_disk_alarm_watches_a_metric_that_is_published(template: dict) -> None:
    """REGRESSION, AND IT WAS LIVE IN PRODUCTION FOR A WHOLE DEPLOYMENT.

    A CloudWatch alarm matches a dimension set EXACTLY, never a subset. The
    alarm named {InstanceId, path}; the disk plugin emits path, device AND
    fstype, so the published signature was {InstanceId, path=/,
    device=nvme0n1p1, fstype=ext4}. Nothing matched, no datapoint ever arrived,
    and `TreatMissingData: breaching` -- chosen deliberately, to catch an agent
    that stops reporting -- fired on the first evaluation and never cleared. The
    volume was at 13.97% and the alarm had been shouting since day one.

    THE OLD VERSION OF THIS TEST PASSED THROUGHOUT. It asserted that Dimensions
    exists and contains InstanceId, which was true of the broken alarm and is
    true of the fixed one, so it could not tell them apart. The defect is a
    CONTRACT BETWEEN TWO FILES, so the assertion has to read both of them: the
    alarm's dimension set must be one the agent is configured to publish.
    """
    alarm = template["Resources"]["AlarmDiskSpace"]["Properties"]
    assert "Dimensions" in alarm, "the disk alarm would sit permanently in ALARM"
    named = {d["Name"] for d in alarm["Dimensions"]}

    metrics = _agent_config()["metrics"]
    published = [set(group) for group in metrics.get("aggregation_dimensions", [])]

    assert named in published, (
        f"AlarmDiskSpace names dimensions {sorted(named)}, which the CloudWatch "
        f"agent does not publish. Its aggregation_dimensions produce "
        f"{[sorted(p) for p in published]}, and its detailed disk series also "
        f"carries device/fstype. An alarm matches a dimension set exactly, so "
        f"this alarm would receive no datapoints and sit permanently in ALARM."
    )
    # The pair itself, spelled out: path is a mount point and survives instance
    # replacement; device and fstype do not and must stay out of the alarm.
    assert named == {"InstanceId", "path"}, sorted(named)
    assert {d["Name"]: d["Value"] for d in alarm["Dimensions"]}.get("path") == "/"
    assert "device" not in named and "fstype" not in named, (
        "device is nvme0n1p1 on a Nitro instance and xvda1 on an older family, "
        "and fstype follows the AMI -- naming either here works until the "
        "instance is replaced"
    )


def test_the_alarm_and_the_agent_agree_on_the_namespace(template: dict) -> None:
    """The other half of the same contract, and it is easy to miss.

    The alarm's Namespace is `!Ref ProjectName`; the agent's is the literal
    string "ramos". They agree only because ProjectName defaults to "ramos".
    Change that default and the alarm watches a namespace nothing publishes to
    -- the same permanently-ALARM failure as the dimension mismatch, arriving
    from a parameter that looks unrelated.
    """
    agent_namespace = _agent_config()["metrics"]["namespace"]
    project_default = template["Parameters"]["ProjectName"]["Default"]
    assert agent_namespace == project_default, (
        f"the agent publishes to namespace {agent_namespace!r} but the alarms "
        f"watch !Ref ProjectName, which defaults to {project_default!r}"
    )
    # The alarm must not hardcode a namespace of its own either.
    assert template["Resources"]["AlarmDiskSpace"]["Properties"]["Namespace"] is None, (
        "Namespace should stay !Ref ProjectName -- the fixture flattens "
        "intrinsics to None, so a literal string here means it was hardcoded"
    )


def test_memory_metrics_survive_the_disk_aggregation() -> None:
    """`aggregation_dimensions` was added for the disk alarm; memory must not be
    collateral damage.

    mem_used_percent carries only InstanceId -- it has no `path` -- so it
    matches the ["InstanceId","path"] set not at all. ["InstanceId"] is listed
    alongside it deliberately, so that memory keeps a roll-up whichever way the
    agent treats aggregation: if aggregated series are published IN ADDITION to
    the detailed ones, this is a harmless duplicate; if they REPLACE them, it is
    the only thing keeping the memory metric alive. Listing it costs one extra
    disk series and removes the need to be certain which.
    """
    metrics = _agent_config()["metrics"]
    assert "mem" in metrics["metrics_collected"], "the memory metric was dropped"
    groups = [set(g) for g in metrics["aggregation_dimensions"]]
    assert {"InstanceId"} in groups, (
        "mem_used_percent has only the InstanceId dimension. Without an "
        "['InstanceId'] aggregation set it matches none of them, and whether it "
        "survives then depends on an agent behaviour this repository cannot "
        "verify without AWS."
    )


def test_the_agent_keeps_the_volatile_disk_dimensions_out() -> None:
    """`drop_device` is the other half of the contract above.

    Without it the detailed series still carries a device name that changes with
    the instance family, which is what made the original alarm impossible to
    write correctly by hand.
    """
    disk = _agent_config()["metrics"]["metrics_collected"]["disk"]
    assert disk.get("drop_device") is True
    assert disk.get("resources") == ["/"], (
        "the alarm names path=/ only; collecting other filesystems publishes "
        "series nothing watches"
    )


def test_the_disk_alarm_does_not_evaluate_faster_than_the_agent_reports(
    template: dict,
) -> None:
    """An alarm whose period is shorter than the publishing interval sees gaps,
    and with `TreatMissingData: breaching` every gap is an alert.

    READ FROM THE PARSED TEMPLATE, NOT THE TEXT, and that is not a style
    preference. The first version of this test searched the raw YAML for
    `AlarmDiskSpace:.*?TreatMissingData:\\s*(\\w+)` -- and the explanatory
    comment above the alarm quotes the string `TreatMissingData: breaching`
    while describing the outage, so the non-greedy match stopped on the PROSE
    and reported `breaching` no matter what the directive said. A negative
    control that flipped the real directive to `notBreaching` passed. It is the
    same assert-on-a-comment failure the rest of this file keeps finding, one
    level in.
    """
    alarm = template["Resources"]["AlarmDiskSpace"]["Properties"]
    interval = (
        _agent_config()["metrics"]["metrics_collected"]["disk"]
        ["metrics_collection_interval"]
    )

    assert alarm["TreatMissingData"] == "breaching", (
        "TreatMissingData: breaching is deliberate -- an agent that stopped "
        "reporting is itself the thing worth knowing about, and it is half of "
        "what this alarm is for"
    )
    assert int(alarm["Period"]) >= interval, (
        f"alarm period {alarm['Period']}s is shorter than the agent's "
        f"{interval}s disk interval; every gap between datapoints would alert"
    )
    assert int(alarm["Threshold"]) == 85
    assert alarm["ComparisonOperator"] == "GreaterThanThreshold"
    assert alarm["Statistic"] == "Maximum"


# --------------------------------------------------- the agent's log source


def test_the_agent_only_tails_files_it_has_permission_to_read() -> None:
    """REGRESSION. `/ramos/app` had ZERO log streams in production.

    The agent was told to tail two files it could not open:

        /var/log/syslog                       0640 syslog:adm, cwagent not in adm
        /var/log/amazon/ssm/...agent.log      parents are 0700 root:root

    and said so once per retry in its own log -- "Failed to tail file
    /var/log/syslog: permission denied" -- where nothing was reading. The unit
    was active, the config was schema-valid, the stack was CREATE_COMPLETE.

    The repair is a dedicated rsyslog-written file whose GROUP is cwagent, not
    wider permissions on the host's own logs. This test pins the source list to
    that decision: a future edit that points the agent back at an adm-group or
    root-only path fails here rather than in six months of silence.
    """
    collect = _agent_config()["logs"]["logs_collected"]["files"]["collect_list"]
    paths = [entry["file_path"] for entry in collect]
    assert paths, "the agent collects no logs at all"

    for path in paths:
        assert path.startswith("/var/log/ramos/"), (
            f"{path} is not under /var/log/ramos, the one directory bootstrap.sh "
            f"gives the cwagent group. /var/log/syslog is 0640 syslog:adm and "
            f"/var/log/amazon/ssm is 0700 root:root -- the agent cannot read "
            f"either, and widening them is not the repair."
        )
    for forbidden in ("/var/log/syslog", "/var/log/auth.log",
                      "/var/log/amazon/ssm/amazon-ssm-agent.log"):
        assert forbidden not in paths, f"{forbidden} is unreadable by cwagent"

    # The group name still has to describe what is in it.
    groups = {entry["log_group_name"] for entry in collect}
    assert groups == {"/ramos/app"}, groups

    # RETENTION IS NOT DECLARED HERE, and this assertion was inverted rather
    # than deleted. It used to require retention_in_days == 30 in this file,
    # which is a second declaration of a value CloudFormation owns -- see
    # `test_retention_is_owned_by_cloudformation_alone` for what that cost.
    for entry in collect:
        assert "retention_in_days" not in entry, (
            "the agent declares retention for a log group the stack owns; that "
            "makes it call logs:DescribeLogGroups, which its role deliberately "
            "does not allow"
        )


def test_retention_is_owned_by_cloudformation_alone(template: dict) -> None:
    """REGRESSION. One value, two owners, and the second one had no permission.

    `AppLogGroup` is created by the stack with `RetentionInDays: 30` and a CMK,
    and the instance role deliberately omits `logs:CreateLogGroup` -- the
    template says so beside that statement and README.md says so again. The
    agent config nonetheless declared `retention_in_days: 30`. The number
    matched; the ownership did not. Declaring it makes the agent try to MANAGE
    the group rather than write to it, and production logged the result on a
    loop:

        AccessDeniedException: not authorized to perform logs:DescribeLogGroups

    Nothing broke -- streams were created, events and metrics uploaded. The
    agent simply asked a question its role is not allowed to ask, for ever.

    THE FIX IS TO STOP ASKING, NOT TO WIDEN IAM. This test pins both halves, so
    that a future engineer who meets the AccessDenied cannot resolve it by
    granting DescribeLogGroups (and then PutRetentionPolicy) to a runtime agent
    on an internet-adjacent instance, to buy agreement on a number the stack
    already sets.
    """
    group = template["Resources"]["AppLogGroup"]["Properties"]
    assert group["RetentionInDays"] == 30, "CloudFormation must keep owning retention"
    assert "KmsKeyId" in group, "the CMK on the log group must stay"

    agent = _agent_config()
    for entry in agent["logs"]["logs_collected"]["files"]["collect_list"]:
        assert "retention_in_days" not in entry, (
            "retention belongs to infrastructure.yaml; declaring it in the agent "
            "config is what causes the logs:DescribeLogGroups AccessDenied"
        )

    # IAM must not have been broadened to make the redundant declaration work.
    statements = template["Resources"]["InstanceRole"]["Properties"]["Policies"]
    actions = {
        action
        for policy in statements
        for statement in policy["PolicyDocument"]["Statement"]
        for action in (statement["Action"] if isinstance(statement["Action"], list)
                       else [statement["Action"]])
    }
    for forbidden in ("logs:DescribeLogGroups", "logs:PutRetentionPolicy",
                      "logs:CreateLogGroup", "logs:DeleteLogGroup",
                      "logs:DeleteRetentionPolicy"):
        assert forbidden not in actions, (
            f"{forbidden} was granted to the instance role. The agent does not "
            f"own the log group; removing its retention declaration is the fix, "
            f"not extending what it may do to infrastructure."
        )
    # The permissions it legitimately needs are still there.
    assert {"logs:CreateLogStream", "logs:PutLogEvents"} <= actions


def test_bootstrap_precreates_the_log_file_root_owns_the_group(template: dict) -> None:
    """REGRESSION, and the defect is a privilege-drop race one file wide.

    The drop-in asks rsyslog for `fileOwner="syslog" fileGroup="cwagent"`. For
    the DIRECTORY root would honour that; for the FILE rsyslog does not, because
    it has already dropped to syslog:syslog and a process running as syslog
    cannot chown into a group it is not in. Production's first creation failed:

        omfile: chown for file '/var/log/ramos/app.log' failed:
        Operation not permitted

    leaving `-rw-r----- syslog:syslog`, unreadable by cwagent -- with a correct
    directory and a correct rotation contract on either side of it.

    The asymmetry with logrotate is the tell and is why this survived review:
    `create 0640 syslog cwagent` works because LOGROTATE RUNS AS ROOT. Only the
    first creation is exposed, so every rotation afterwards is right.

    So root must create the file. Asserted on the executable lines, in order,
    and asserted NOT to truncate.
    """
    script = read("bootstrap.sh")
    executable = "\n".join(
        line for line in script.splitlines() if not line.strip().startswith("#")
    )

    # 1/2/3. it exists, with the right owner:group and mode.
    assert "touch /var/log/ramos/app.log" in executable, (
        "bootstrap does not pre-create the log file; rsyslog cannot chown it "
        "into the cwagent group after dropping privileges"
    )
    assert "chown syslog:cwagent /var/log/ramos/app.log" in executable
    assert "chmod 0640 /var/log/ramos/app.log" in executable

    # 4. NON-DESTRUCTIVE. `install` would truncate a log that already has lines
    #    in it, which an interrupted first provisioning can easily produce.
    #
    #    Scoped to the lines that actually touch app.log. A bare "truncate"
    #    token over the whole script matched an unrelated error message about a
    #    truncated CA certificate -- a false positive of exactly the kind these
    #    assertions are supposed to avoid.
    app_log_lines = [
        line for line in executable.splitlines()
        if "/var/log/ramos/app.log" in line
    ]
    assert app_log_lines, "nothing in the executable script names app.log"
    for destructive in ("install ", "truncate", "rm ", "rm -f", "cp /dev/null",
                        "> /var/log/ramos/app.log", ": >", "tee "):
        offenders = [ln for ln in app_log_lines if destructive in ln]
        assert not offenders, (
            f"{destructive!r} discards an existing log; this step has to be "
            f"idempotent across an interrupted first provisioning: {offenders}"
        )

    # 5. ORDERING. rsyslog must open a file that is already correct.
    precreate = executable.index("touch /var/log/ramos/app.log")
    chown = executable.index("chown syslog:cwagent /var/log/ramos/app.log")
    chmod = executable.index("chmod 0640 /var/log/ramos/app.log")
    restart = executable.index("systemctl restart rsyslog")
    mkdir = executable.index("install -d -o syslog -g cwagent -m 0750 /var/log/ramos")
    assert mkdir < precreate < chown < chmod < restart, (
        "the file must be created and owned before rsyslog is restarted; "
        f"indices mkdir={mkdir} touch={precreate} chown={chown} "
        f"chmod={chmod} restart={restart}"
    )

    # 6. the rotation contract that already worked is untouched.
    assert "create 0640 syslog cwagent" in executable, (
        "logrotate must keep recreating the file with the cwagent group; it "
        "runs as root, which is why that half was never broken"
    )

    # And no weakening crept in to make this easier.
    for weakening in ("usermod -aG adm cwagent", "gpasswd -a cwagent adm",
                      "usermod -aG cwagent syslog", "chmod 777", "chmod 0777",
                      "chmod o+r /var/log/ramos"):
        assert weakening not in executable, f"bootstrap weakens the host: {weakening}"


def test_bootstrap_provisions_the_log_path_and_proves_the_agent_can_read_it() -> None:
    """The check this replaces asked a weaker question than the one that decided
    the outcome -- exactly the icacls failure the script is full of warnings
    about. `[ -s /var/log/syslog ]` was true on a host shipping no logs at all.

    What has to be asserted is the whole chain: the directory exists with the
    cwagent group, rsyslog is told to write it with that group, logrotate
    RECREATES it with that group, and the script reads the result back AS
    cwagent rather than as root.
    """
    script = read("bootstrap.sh")

    assert "install -d -o syslog -g cwagent -m 0750 /var/log/ramos" in script, (
        "the log directory must be group-readable by the agent"
    )
    assert 'fileGroup="cwagent"' in script, "rsyslog must write the file to that group"
    assert "create 0640 syslog cwagent" in script, (
        "without the group on logrotate's `create`, the first rotation recreates "
        "the file as syslog:adm and the agent goes silent at midnight on day one"
    )
    assert "sudo -u cwagent test -r /var/log/ramos/app.log" in script, (
        "bootstrap must read the log back as cwagent; 'the file exists' is the "
        "question that passed for a whole deployment that shipped nothing"
    )
    assert "sudo -u cwagent test -x /var/log/ramos" in script

    # And it must no longer gate on the file it could never read.
    executable = "\n".join(
        line for line in script.splitlines() if not line.strip().startswith("#")
    )
    assert "[ -s /var/log/syslog ]" not in executable, (
        "the old check is back; it passes on a host whose agent can read nothing"
    )

    # The host's permissions are not to be widened to make monitoring work.
    for weakening in ("usermod -aG adm cwagent", "gpasswd -a cwagent adm",
                      "chmod 777", "chmod o+r /var/log/syslog",
                      "chmod 755 /var/log/amazon"):
        assert weakening not in executable, f"bootstrap weakens the host: {weakening}"
    assert 'run_as_user": "root"' not in read("cloudwatch-agent.json")


def test_the_bootstrap_header_does_not_read_as_safe_to_rerun_in_production() -> None:
    """The runbook's no-rerun rule has to survive the artifact boundary.

    `deploy/aws/README.md` carries the rule and the targeted alternative, and it
    is deliberately NOT in the canonical EC2 path list -- it is an operator
    document read on the workstation. `bootstrap.sh` IS shipped. So on the
    instance the only thing an operator has to hand said, in full:

        It is idempotent: every step checks before acting, so a re-run after a
        fixed failure resumes rather than duplicating.

    True, and about a half-provisioned host. Read alone on a live one it is an
    invitation to replay a script that reinstalls packages, rewrites unit files
    and restarts every service -- which is exactly what the runbook forbids, in
    a file that is not there to forbid it.

    ASSERTED SEMANTICALLY, NOT AGAINST ONE PARAGRAPH. Pinning the wording would
    fail on any rewrite and prove nothing about meaning. What has to hold is
    that the header states both halves: what the script IS for, and that it is
    not for replaying on an existing production instance.
    """
    script = read("bootstrap.sh")
    header = script[: script.index("set -euo pipefail")]
    prose = " ".join(
        line.lstrip("#").strip() for line in header.splitlines() if line.startswith("#")
    )
    lowered = prose.lower()

    # The claim itself stays. It is true, and it is what makes resuming a failed
    # first run safe; the defect was that it stood alone.
    assert "idempotent" in lowered, "the idempotency note was removed rather than qualified"

    # EVERY CHECK BELOW REQUIRES CO-OCCURRENCE IN ONE SENTENCE, and two of them
    # did not at first. A bare `resum|interrupted` search passed on the original
    # "a re-run after a fixed failure resumes rather than duplicating" -- the very
    # sentence being qualified -- and a bare "readme.md" search passed on two
    # unrelated mentions elsewhere in the header. Both negative controls slipped
    # through until the assertions were tied to the sentence that has to carry
    # the meaning.
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", prose) if s.strip()]

    # (1) what it IS for: first provisioning, and resuming an interrupted one.
    assert re.search(r"(first|initial) provisioning", lowered), (
        "the header does not say the script is for FIRST provisioning"
    )
    assert re.search(r"fresh or replacement|fresh/replacement|replacement instance", lowered)
    assert [
        s for s in sentences
        if re.search(r"\b(resum\w*|interrupted)\b", s, re.IGNORECASE)
        and re.search(r"\b(first|initial)\b", s, re.IGNORECASE)
    ], (
        "no sentence ties resuming to an interrupted FIRST provisioning; "
        "'resumes rather than duplicating' in the idempotency note is not that "
        "statement, it is the claim being qualified"
    )

    # (2)+(3) what it is NOT for. One sentence has to carry a prohibition, a
    # re-run verb and an existing-production subject together -- any of the
    # three alone is satisfied by prose that means something else.
    prohibitions = [
        s for s in sentences
        if re.search(r"\b(do not|don't|must not|never)\b", s, re.IGNORECASE)
        and re.search(r"\b(re-?run|re-?play|replay|repeat)\w*\b", s, re.IGNORECASE)
        and re.search(r"\b(production|existing|already provisioned|accepted)\b", s, re.IGNORECASE)
    ]
    assert prohibitions, (
        "no sentence in the bootstrap header forbids replaying the whole script "
        "on an existing production instance. README.md says so, but README.md "
        "is not shipped in the EC2 artifact -- this file is."
    )

    # The qualification must come AFTER the claim it qualifies: an operator
    # reads downward, and a warning above the sentence that prompts the mistake
    # is a warning about something they have not read yet.
    assert lowered.index("idempotent") < lowered.index(prohibitions[0].lower()[:40])

    # (3) where to go instead. The pointer has to be IN the redirect, not merely
    # somewhere in the header -- README.md is mentioned twice more for unrelated
    # reasons, and a bare containment check passed with the redirect gutted.
    assert [
        s for s in sentences
        if "readme.md" in s.lower()
        and re.search(r"\b(instead|procedure|rollout|maintenance)\b", s, re.IGNORECASE)
    ], (
        "no sentence sends the operator to deploy/aws/README.md for the targeted "
        "procedure; other mentions of the runbook in this header are not that"
    )

    # (4) what to do if it is not on the host.
    assert "readme.md" in lowered, "the header does not point at the runbook"
    assert re.search(r"not\s+(on this host|present|shipped)", lowered) and \
        re.search(r"\bstop\b", lowered), (
            "the header does not tell an operator to stop and obtain the runbook "
            "when it is absent from the host"
        )

    # And the inverse must never reappear: an unconditional all-clear.
    for unconditional in ("safe to re-run", "safe to rerun", "always safe",
                          "re-run at any time", "rerun at any time"):
        assert unconditional not in lowered, (
            f"the header carries an unconditional {unconditional!r} claim"
        )

    # Comments only -- the requirement was explicitly not to add runtime gates
    # that could break unattended first provisioning.
    executable = "\n".join(
        line for line in header.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    assert executable.strip() in ("", "#!/usr/bin/env bash"), (
        f"the header gained executable statements: {executable!r}"
    )
    for interactive in ("read -p", "read -r -p", "RAMOS_CONFIRM", "--force",
                        "Are you sure", "confirm"):
        assert interactive not in script, (
            f"{interactive!r} would break unattended first provisioning"
        )


def test_the_rsyslog_rule_is_scoped_to_this_deployments_units() -> None:
    """`/ramos/app` has to keep describing what is in it.

    The rule needs a third clause, because neither `ramos` nor `cloudflared`
    carries the messages that explain why the application STOPPED: a
    MemoryMax= breach is logged by `kernel` and by `systemd`, not by the unit
    being killed. The question is how wide that clause is.

    An earlier draft used `$syslogseverity <= 3` -- every err-or-higher message
    from any facility -- which would have put cron, apt and sshd failures into a
    log group named for the application. This pins the narrower selector:
    systemd and kernel messages that NAME one of this deployment's units. A
    cgroup OOM qualifies because the kernel's line carries
    `oom_memcg=/system.slice/ramos.service`.
    """
    script = read("bootstrap.sh")
    rule = script[script.index("cat > /etc/rsyslog.d/49-ramos.conf"):]
    rule = rule[: rule.index("\nRSYSLOG\n")]
    executable = "\n".join(
        line for line in rule.splitlines() if not line.strip().startswith("#")
    )

    assert "$syslogseverity" not in executable, (
        "a bare severity match sweeps unrelated host and daemon errors into "
        "/ramos/app; scope the clause to this deployment's units instead"
    )
    assert '$programname == "ramos"' in executable
    assert '$programname == "cloudflared"' in executable
    for unit in ("ramos.service", "ramos-secrets.service", "cloudflared.service"):
        assert f'$msg contains "{unit}"' in executable, (
            f"the failure-context clause does not match {unit}; an OOM or a "
            f"failed start would not be explained in the log group"
        )
    assert '$programname == "systemd"' in executable
    assert '$programname == "kernel"' in executable
    # Still no `stop`: the host's own logging must be unchanged by this.
    assert "stop" not in executable.split("action(")[0]


def test_the_alarm_topic_has_no_address_baked_into_source(template: dict) -> None:
    """AlarmEmail is a required parameter with no default, and must stay that
    way: a default would put somebody's address in version control, and an
    empty one used to produce a CREATE_COMPLETE stack with no alarms at all."""
    parameter = template["Parameters"]["AlarmEmail"]
    assert "Default" not in parameter, (
        "a default AlarmEmail either embeds an address in source or silently "
        "deploys alarms nobody receives"
    )
    text = read("infrastructure.yaml")
    addresses = re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", text)
    assert not addresses, f"an email address is embedded in the template: {addresses}"


def test_the_runbook_blocks_on_monitoring_that_is_wired_but_not_delivering() -> None:
    """SNS IS NOT A SOURCE DEFECT AND THE TEMPLATE CANNOT FIX IT.

    What is established: the template declares an email subscription, AlarmEmail
    is a required parameter and was supplied at stack creation, the topic exists
    and all four alarms reference it -- and the live topic reported zero
    confirmed and zero pending subscriptions. The subscription is absent.

    WHICH LIFECYCLE EVENT REMOVED OR PREVENTED IT IS NOT ESTABLISHED, and this
    test does not assert one. It does not need to: the operational consequence
    is the same either way, and it is that a stack update is not the repair.
    With the Subscription property unchanged, CloudFormation has nothing to act
    on; only re-subscribing and confirming creates it.

    So nothing local can detect or repair this. What source can do is refuse to
    call the deployment finished until an operator has checked, which is what
    step 11b is -- alongside the two defects that were equally invisible to
    CloudFormation: a permanently-ALARM alarm and an empty log group.
    """
    runbook = read("README.md")
    assert "BLOCKING MONITORING-ACCEPTANCE CHECK" in runbook

    for required in (
        "aws sns get-topic-attributes",          # confirmed subscriber
        "SubscriptionsConfirmed",
        "aws cloudwatch list-metrics --namespace ramos",   # dimension set is real
        "--state-value ALARM",                   # nothing stuck in ALARM
        "aws logs describe-log-streams",         # the group is receiving
        "sudo -u cwagent test -r /var/log/ramos/app.log",
    ):
        assert required in runbook, (
            f"step 11b does not check: {required}"
        )
    assert "do not treat the deployment as" in runbook.lower()


def test_the_runbook_does_not_send_an_operator_to_rerun_bootstrap_on_production() -> None:
    """A standing operational rule, and a monitoring change is exactly the shape
    of change that tempts somebody to break it.

    `bootstrap.sh` is idempotent, which is not the point. It reinstalls packages,
    rewrites unit files and restarts services across the whole host; a change to
    two config files and two daemons earns none of that on a live instance
    serving traffic. The runbook has to offer a delta for a running host, and it
    has to be distinguishable from the fresh-instance path rather than left for
    the operator to infer.
    """
    runbook = read("README.md")
    section = runbook[runbook.index("Applying a monitoring change to an instance"):]
    section = section[: section.index("### 11a.")]

    assert "Do NOT re-run `bootstrap.sh` on a provisioned production instance"in section
    assert "Fresh or replacement instance" in section and "Existing production instance" in section

    # The delta itself has to be present, or the rule is an instruction with no
    # alternative -- which is how rules get ignored.
    for step in ("/etc/rsyslog.d/49-ramos.conf", "/etc/logrotate.d/ramos",
                 "install -d -o syslog -g cwagent -m 0750 /var/log/ramos",
                 "rsyslogd -N1", "amazon-cloudwatch-agent-ctl",
                 "sudo -u cwagent test -r /var/log/ramos/app.log"):
        assert step in section, f"the existing-instance delta omits: {step}"

    # And it must say what it does NOT restart, because that is the risk an
    # operator is weighing.
    assert "`ramos.service` is NOT restarted" in section

    # A rollback that has no restore point is not a rollback, and checking that
    # the word ".bak" appears is not enough to tell the difference -- the
    # restore command mentions it either way. Both halves, in order.
    live = "/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json"
    backup = "/root/amazon-cloudwatch-agent.json.bak"
    take = section.find(f"cp -a {live}")
    restore = section.find(f"cp -a {backup}")
    assert take != -1, (
        "the rollout overwrites the agent config without copying it aside first; "
        "the rollback below would have nothing to restore from"
    )
    assert restore != -1, "the rollback does not restore the saved agent config"
    assert take < restore, "the backup must be taken before it is restored"
    assert "Rollback" in section

    # The stale HOME drop-in instruction must not reappear: it was removed from
    # the instance and ramos.service carries the setting canonically.
    assert "ramos.service.d" not in runbook and "home.conf" not in runbook


def test_the_storage_parameter_cannot_exceed_the_autoscaling_ceiling(template: dict) -> None:
    """RDS requires MaxAllocatedStorage > AllocatedStorage, so a parameter range
    wider than the hardcoded ceiling lets an operator pick a documented, allowed
    value that RDS then rejects at creation."""
    allowed_max = template["Parameters"]["DBAllocatedStorage"]["MaxValue"]
    ceiling = template["Resources"]["Database"]["Properties"]["MaxAllocatedStorage"]
    assert allowed_max < ceiling


def test_cloudwatch_logs_gets_the_region_scoped_kms_principal() -> None:
    """CloudWatch Logs requires `logs.<region>.amazonaws.com` for a CMK-encrypted
    log group, not the bare global form. With the wrong one the log group fails
    to create and the whole stack rolls back."""
    text = read("infrastructure.yaml")
    assert "logs.${AWS::Region}.amazonaws.com" in text
    assert "Service: [rds.amazonaws.com, s3.amazonaws.com, logs.amazonaws.com]" not in text


def test_the_instance_requires_imdsv2(template: dict) -> None:
    """IMDSv1 answers an unauthenticated GET.

    Any server-side request forgery in an application that makes outbound HTTP
    calls -- which this one does, to the vendor API -- would otherwise return
    the instance role's credentials.
    """
    options = template["Resources"]["AppInstance"]["Properties"]["MetadataOptions"]
    assert options["HttpTokens"] == "required"
    assert options["HttpPutResponseHopLimit"] == 1


# ------------------------------------------- security-group rule descriptions
#
# THIS SECTION EXISTS BECAUSE THE FIRST REAL DEPLOYMENT ROLLED BACK ON IT.
#
#   AppSecurityGroup  CREATE_FAILED
#   Invalid rule description. Valid descriptions are strings less than 256
#   characters from the following set:
#   a-zA-Z0-9. _-:/()#,@[]+=&;{}!$*
#
# The offending description began "cloudflared's QUIC transport", and the
# apostrophe is not in that set. Every other resource in the stack was
# cancelled behind it and the whole thing reached ROLLBACK_COMPLETE.
#
# WHY NOTHING CAUGHT IT. The template is pure ASCII and a non-ASCII sweep runs
# over it green -- U+0027 is ASCII. EC2's permitted set is NARROWER than ASCII,
# so a deny-list of "weird characters" cannot express it and only an ALLOW-LIST
# can. That is the whole lesson, and it is why the check below is written as a
# permitted set rather than as a list of things to avoid.
#
# SCOPE, DELIBERATELY NARROW. This constraint belongs to EC2 security-group
# RULE descriptions and to nothing else. `GroupDescription` on the group itself
# has a different (255-char) constraint, already covered by
# test_no_security_group_description_exceeds_the_ec2_limit in the sibling
# module; an IAM role's Description, an RDS description and a CloudFormation
# parameter Description are all different again. Applying this alphabet to any
# of them would fail correct templates, so the collector below matches on
# resource type and property position, never on the name "Description".

#: EC2's documented permitted set for a security-group rule description:
#: letters, digits, spaces, and . _ - : / ( ) # , @ [ ] + = & ; { } ! $ *
#: Written out character by character rather than as a regex range, because a
#: range is exactly where a stray metacharacter hides.
SG_RULE_DESCRIPTION_ALPHABET = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    " ._-:/()#,@[]+=&;{}!$*"
)

#: "strings less than 256 characters", per the API error.
SG_RULE_DESCRIPTION_MAX = 255


def _rule_descriptions(resources: dict) -> list[tuple[str, str, object]]:
    """Every EC2 security-group RULE description in the template.

    Both shapes: inline under a group's SecurityGroupIngress/Egress, and
    standalone AWS::EC2::SecurityGroupIngress / ::SecurityGroupEgress
    resources. The PostgreSQL egress rule is standalone -- it has to be, to
    break a circular dependency -- so a collector that only looked inside
    groups would have skipped a real rule.
    """
    found: list[tuple[str, str, object]] = []
    for name, body in resources.items():
        kind = body["Type"]
        props = body.get("Properties", {})
        if kind == "AWS::EC2::SecurityGroup":
            for direction in ("SecurityGroupIngress", "SecurityGroupEgress"):
                for i, rule in enumerate(props.get(direction) or []):
                    if "Description" in rule:
                        found.append((f"{name}.{direction}[{i}]",
                                      str(rule.get("FromPort")), rule["Description"]))
        elif kind in ("AWS::EC2::SecurityGroupIngress", "AWS::EC2::SecurityGroupEgress"):
            if "Description" in props:
                found.append((name, str(props.get("FromPort")), props["Description"]))
    return found


def test_every_security_group_rule_description_is_accepted_by_ec2(
    referenced: dict,
) -> None:
    """REGRESSION. This is the defect that rolled back the first deployment.

    Read from the `referenced` fixture rather than the flattened one on
    purpose: a description written as `!Sub` flattens to None, and a check that
    skips None would pass over the one description it could not read.
    """
    rules = _rule_descriptions(referenced["Resources"])
    assert rules, "no security-group rule descriptions found -- the collector is broken"

    problems = []
    for where, port, description in rules:
        if not isinstance(description, str):
            problems.append(
                f"{where} (port {port}): description is not a literal string "
                f"({description!r}); this check cannot validate what EC2 will "
                f"receive, so resolve it or drop it"
            )
            continue
        if len(description) > SG_RULE_DESCRIPTION_MAX:
            problems.append(
                f"{where} (port {port}): {len(description)} characters, over "
                f"EC2's limit of {SG_RULE_DESCRIPTION_MAX}"
            )
        illegal = sorted({c for c in description if c not in SG_RULE_DESCRIPTION_ALPHABET})
        if illegal:
            rendered = ", ".join(f"U+{ord(c):04X} {c!r}" for c in illegal)
            problems.append(
                f"{where} (port {port}): character(s) EC2 rejects: {rendered}. "
                f"Permitted: A-Za-z0-9, space, and ._-:/()#,@[]+=&;{{}}!$*"
            )

    assert not problems, (
        "security-group rule descriptions EC2 will refuse -- this fails the "
        "CreateSecurityGroup call and rolls the whole stack back:\n  "
        + "\n  ".join(problems)
    )


def test_that_check_actually_rejects_what_ec2_rejects() -> None:
    """The validator, validated. A check that cannot fail is not a check.

    The first deployment failed on a character an ASCII sweep called clean, so
    the thing most worth pinning here is that the alphabet is genuinely
    narrower than ASCII -- and that it stays that way after somebody
    "simplifies" it into a regex range.
    """
    def rejected(text: str) -> bool:
        return (
            len(text) > SG_RULE_DESCRIPTION_MAX
            or any(c not in SG_RULE_DESCRIPTION_ALPHABET for c in text)
        )

    # The exact string that rolled the stack back, and its ASCII siblings.
    assert rejected("cloudflared's QUIC transport"), (
        "the apostrophe is accepted again -- this is the original defect"
    )
    for bad, why in [
        ('a "quoted" phrase', "double quote"),
        ("what?", "question mark"),
        ("100% done", "percent"),
        ("back\\slash", "backslash"),
        ("a`tick", "backtick"),
        ("a~tilde", "tilde"),
        ("a|pipe", "pipe"),
        ("a<b", "less-than"),
        ("a^b", "caret"),
        ("x" * 256, "over the 255 limit"),
        # Unicode, which a non-ASCII sweep WOULD have caught -- kept so the
        # check covers both failure modes rather than only the surprising one.
        ("cloudflared\u2019s transport", "right single quotation mark"),
        ("HTTP/2 \u2014 faster", "em dash"),
        ("caf\u00e9", "accented letter"),
        ("\u201csmart\u201d", "smart double quotes"),
    ]:
        assert rejected(bad), f"{why} is accepted but EC2 rejects it"

    # And it must not reject what EC2 allows, or it fails correct templates.
    for good in [
        "DNS to the VPC resolver",
        "QUIC transport for cloudflared. Without this it silently falls back "
        "to HTTP/2 over 443 -- which works, and is slower, and gives no signal "
        "that it happened.",
        "Cloudflare tunnel, Unusual Whales, SSM, CloudWatch, S3, apt",
        "._-:/()#,@[]+=&;{}!$*",
        "x" * 255,
    ]:
        assert not rejected(good), f"a valid description is refused: {good[:60]!r}"


def test_every_group_description_is_accepted_by_ec2(referenced: dict) -> None:
    """`GroupDescription` has the SAME restricted alphabet, and nothing checked it.

    Found while verifying the rule-description fix: the constraint EC2 documents
    for `CreateSecurityGroup`'s GroupDescription is the same set as for a rule
    description -- A-Za-z0-9, spaces, and ._-:/()#,@[]+=&;{}!$* -- and the only
    check that existed for it was a 255-character length test in the sibling
    module. Both of this template's group descriptions happen to be clean, so
    this fixes no live defect; what it fixes is that the guard written for the
    rollback had a hole of exactly the shape that caused the rollback. These are
    paragraphs of prose, and the next edit to one is a plausible place for an
    apostrophe to arrive.

    THIS IS A SEPARATE TEST, not an extension of the rule-description collector,
    because it is a different property on a different API field. It is also as
    far as the alphabet is applied: a CloudFormation parameter Description, an
    IAM role Description and an RDS description are free text with different
    limits, and four apostrophes live in parameter descriptions in this very
    template, correctly. Widening this check to every key named "Description"
    would fail a correct template.
    """
    groups = [
        (name, body)
        for name, body in referenced["Resources"].items()
        if body["Type"] == "AWS::EC2::SecurityGroup"
    ]
    assert groups, "no security groups found -- the collector is broken"

    problems = []
    for name, body in groups:
        description = body["Properties"]["GroupDescription"]
        if not isinstance(description, str):
            problems.append(f"{name}: GroupDescription is not a literal string")
            continue
        if len(description) > SG_RULE_DESCRIPTION_MAX:
            problems.append(
                f"{name}: {len(description)} characters, over EC2's limit of "
                f"{SG_RULE_DESCRIPTION_MAX}"
            )
        illegal = sorted({c for c in description if c not in SG_RULE_DESCRIPTION_ALPHABET})
        if illegal:
            rendered = ", ".join(f"U+{ord(c):04X} {c!r}" for c in illegal)
            problems.append(f"{name}: character(s) EC2 rejects: {rendered}")

    assert not problems, (
        "security-group descriptions EC2 will refuse -- same failure as the "
        "rule-description rollback, one property over:\n  " + "\n  ".join(problems)
    )


def test_the_alphabet_is_not_applied_where_it_does_not_belong(referenced: dict) -> None:
    """The other half of scoping it: this template MUST keep passing.

    Four CloudFormation parameter descriptions in this template contain
    apostrophes -- "The account's EXISTING VPC", and three more. Parameter
    descriptions are free text up to 4000 characters and EC2's alphabet has
    nothing to do with them. If a future edit "helpfully" applies the
    security-group rule to every Description in the file, this test fails and
    says why, rather than somebody deleting correct prose to make a red suite
    green.
    """
    apostrophed = [
        name
        for name, spec in referenced["Parameters"].items()
        if "'" in str(spec.get("Description", ""))
    ]
    assert apostrophed, (
        "no parameter description contains an apostrophe any more. If they were "
        "removed to satisfy a character check, that check is mis-scoped: EC2's "
        "security-group alphabet does not apply to CloudFormation parameters."
    )


# -------------------------------------------------------------- the database


def test_the_database_is_private_encrypted_and_protected(template: dict) -> None:
    db = template["Resources"]["Database"]["Properties"]
    assert db["PubliclyAccessible"] is False, "the single most important line in the template"
    assert db["StorageEncrypted"] is True
    assert db["DeletionProtection"] is True
    assert template["Resources"]["Database"]["DeletionPolicy"] == "Snapshot"


def test_the_database_refuses_plaintext_connections(template: dict) -> None:
    """Both halves are needed and they defend different ends.

    `rds.force_ssl` stops a misconfigured client connecting in the clear;
    `sslmode=verify-full` in DATABASE_URL is what checks the certificate. Either
    alone is defeated by the other end.
    """
    params = template["Resources"]["DBParameterGroup"]["Properties"]["Parameters"]
    assert params["rds.force_ssl"] == "1"
    assert "sslmode=verify-full" in read("README.md")


def test_the_master_password_is_never_in_the_template(template: dict) -> None:
    db = template["Resources"]["Database"]["Properties"]
    assert db["ManageMasterUserPassword"] is True
    assert "MasterUserPassword" not in db, (
        "a literal master password would appear in the template, in the stack "
        "outputs and in the CloudFormation event log"
    )


# --------------------------------------------------------------------- IAM
#
# THE SUBJECT OF THESE MOVED TWICE, AND THEY MOVED WITH IT BOTH TIMES.
#
# Originally they read `InstanceRole` out of `infrastructure.yaml`. When the
# operator turned out to have no IAM permission, the template stopped creating
# the role and these were re-pointed at the README section telling an
# administrator what to build instead. The operator now holds temporary
# administrative access, the template creates the role again, and the template
# is the source of truth again.
#
# The README still documents it -- the administrator asked for an inventory of
# the roles and policies created -- so there are now two statements of the same
# permissions, which is how two statements come to disagree.
# `test_the_documented_policy_matches_the_one_the_stack_creates` is what stops
# that: the record is compared against the thing it records, and a permission
# added to one and not the other fails rather than quietly making the
# administrator's inventory wrong.


def _role() -> dict:
    """The instance role, from the template. The source of truth."""
    yaml = pytest.importorskip(
        "yaml", reason="pyyaml is a dev-only tool and is not in the production lock"
    )

    class Loader(yaml.SafeLoader):
        pass

    def keep(loader, suffix, node):
        name = "Ref" if suffix == "Ref" else f"Fn::{suffix}"
        if isinstance(node, yaml.ScalarNode):
            return {name: loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {name: loader.construct_sequence(node, deep=True)}
        return {name: loader.construct_mapping(node, deep=True)}

    Loader.add_multi_constructor("!", keep)
    doc = yaml.load(read("infrastructure.yaml"), Loader)
    roles = [
        b for b in doc["Resources"].values() if b["Type"] == "AWS::IAM::Role"
    ]
    assert len(roles) == 1, f"expected exactly one IAM role, found {len(roles)}"
    return roles[0]["Properties"]


def _as_list(value) -> list:
    """IAM takes a bare string or a list almost everywhere, and the two are not
    interchangeable to Python. `Resource: "*"` and `Resource: ["*"]` mean the
    same thing to AWS; `!= "*"` catches only the first, and `"x" in value`
    silently changes from substring to membership between them."""
    if isinstance(value, list):
        return value
    return [value]


def _statements(role: dict) -> list:
    out = []
    for policy in role.get("Policies", []):
        for statement in policy["PolicyDocument"]["Statement"]:
            if "Action" not in statement:
                # NotAction is legal and means the OPPOSITE of what everything
                # below assumes. Refuse it with a message rather than raising
                # KeyError from inside a helper.
                pytest.fail(
                    f"a statement in {policy['PolicyName']} has no Action "
                    f"(NotAction is not supported by these checks): {statement}"
                )
            out.append((policy["PolicyName"], statement))
    return out


def _actions(role: dict) -> set:
    out = set()
    for _, statement in _statements(role):
        out.update(_as_list(statement["Action"]))
    return out


def test_the_instance_role_carries_no_s3_permission_at_all() -> None:
    """S3 is deferred from phase 1, and the deferral has to reach the role too.

    Approval is not a reason: S3 IS approved now, and the application still does
    not use it. Half a deferral -- a bucket removed and a grant left behind --
    is a role holding permissions on a resource nobody reviews, which is what an
    added-back bucket would silently inherit rather than be deliberately given.

    THIS IS A CLAIM ABOUT THE INLINE POLICIES AND NOTHING ELSE.
    `AmazonSSMManagedInstanceCore` is an ARN; its contents are AWS's, they
    change without this template changing, and AWS documents it as including
    scoped `s3:GetObject` on the AWS-owned buckets the SSM agent distributes
    itself from. Asserting "this role touches no S3 anywhere" would therefore be
    an overclaim. The true, narrower claim -- no inline grant, and no bucket of
    this firm's -- is what is asserted, and README.md says the same thing in the
    same words.
    """
    s3 = {a for a in _actions(_role()) if a.startswith("s3:")}
    assert not s3, f"S3 is deferred from phase 1 but the role still grants {sorted(s3)}"


def test_the_instance_may_never_read_or_delete_a_backup() -> None:
    """Stated as a prohibition rather than as a shape, so it survives phase 2.

    An instance that can read its own backups is an instance an attacker reads
    every tenant's rows from without touching the database; one that can delete
    them is a step from ransomware. When the bucket comes back, `s3:PutObject`,
    `s3:ListBucket` and `kms:GenerateDataKey` come with it and these three do
    not -- which is also why `backup-logical.sh` verifies an upload with
    `list-objects-v2` rather than `head-object`, HeadObject having no separate
    IAM action and being authorised by `s3:GetObject`.
    """
    actions = _actions(_role())
    for forbidden in ("s3:GetObject", "s3:DeleteObject", "s3:*"):
        assert forbidden not in actions, f"the instance role grants {forbidden}"
    assert "*" not in actions, "the instance role grants every action in AWS"

    readme = read("README.md")
    assert "`s3:GetObject`, ever" in readme, (
        "README.md no longer forbids s3:GetObject in the role's record, so the "
        "next person to hit a head-object failure adds it"
    )


def test_the_instance_role_asks_for_no_iam_permission() -> None:
    """It cannot create a role, pass one, or modify the one it runs under.

    Asserted by absence, because that is how the template expresses it: an
    explicit Deny on a role that grants nothing of the kind reads as a control
    and defends nothing the absence does not already defend. What makes the
    absence a control rather than an oversight is this test.
    """
    role = _role()
    granted = {a for a in _actions(role) if a.startswith(("iam:", "sts:"))}
    assert not granted, f"the instance role reaches IAM: {sorted(granted)}"

    managed = _as_list(role.get("ManagedPolicyArns", []))
    blob = json.dumps(managed)
    for forbidden in ("AdministratorAccess", "IAMFullAccess", "PowerUserAccess"):
        assert forbidden not in blob, f"the role attaches {forbidden}"

    # The trust policy is the other half: only EC2 may assume it.
    trust = role["AssumeRolePolicyDocument"]["Statement"]
    assert len(trust) == 1
    assert trust[0]["Principal"] == {"Service": "ec2.amazonaws.com"}
    assert trust[0]["Action"] == "sts:AssumeRole"


def test_secret_access_is_scoped_to_this_deployments_prefix() -> None:
    """Scoped to this deployment's own prefix, not to every parameter in the
    account -- and the KMS grant conditioned on being reached THROUGH ssm, so
    the role cannot use the key directly against everything else it protects."""
    role = _role()
    actions = _actions(role)
    assert "ssm:GetParameter" in actions
    assert "ssm:*" not in actions

    saw_ssm = saw_kms = False
    for name, statement in _statements(role):
        acts = _as_list(statement["Action"])
        if any(a.startswith("ssm:") for a in acts):
            saw_ssm = True
            assert "Resource" in statement, (
                f"{name} uses NotResource, which these checks cannot reason "
                f"about: {statement}"
            )
            for resource in _as_list(statement["Resource"]):
                blob = json.dumps(resource)
                assert blob != '"*"', "ssm reads every parameter in the account"
                assert "/production/" in blob and "parameter/" in blob, (
                    f"ssm:GetParameter is not scoped to this deployment: {blob}"
                )
        if "kms:Decrypt" in acts:
            saw_kms = True
            via = statement.get("Condition", {}).get("StringEquals", {})
            assert "kms:ViaService" in via, (
                "kms:Decrypt is not conditioned on being reached through SSM, "
                "so the role can use the key directly -- against the EBS "
                "volume's data key, an RDS snapshot's, a future bucket's"
            )
            assert "ssm." in json.dumps(via["kms:ViaService"])
            assert "kms:*" not in acts

    assert saw_ssm, "the role reads no SSM parameter, so it cannot get its secrets"
    assert saw_kms, "the role cannot decrypt a SecureString, so the reads fail"

    # And the template must still not widen it, whatever a later edit adds.
    assert not re.search(r"""Action:\s*["']?ssm:\*""", read("infrastructure.yaml"))


def test_cloudwatch_access_is_scoped_as_far_as_the_apis_allow() -> None:
    """One of these can be resource-scoped and one genuinely cannot.

    `logs:*` is confined to this deployment's log groups. `cloudwatch:PutMetricData`
    supports NO resource-level permission -- there is no metric ARN to name --
    so it is `Resource: "*"` with the namespace condition, which is the only
    scoping AWS offers. Asserted separately so that the `"*"` is visibly the
    documented exception rather than something that crept in.
    """
    role = _role()
    for name, statement in _statements(role):
        acts = _as_list(statement["Action"])
        if any(a.startswith("logs:") for a in acts):
            assert "logs:CreateLogGroup" not in acts, (
                "a role that can create log groups can create one with no "
                "retention policy and no CMK; the stack creates the group"
            )
            for resource in _as_list(statement["Resource"]):
                assert json.dumps(resource) != '"*"', "logs are account-wide"
        if "cloudwatch:PutMetricData" in acts:
            condition = statement.get("Condition", {}).get("StringEquals", {})
            assert "cloudwatch:namespace" in condition, (
                "PutMetricData has no resource-level permission, so without the "
                "namespace condition this is unscoped metric write"
            )


def test_no_long_lived_access_key_exists_anywhere(template: dict) -> None:
    """The instance takes short-lived credentials from the instance profile over
    IMDSv2. A permanent key is a credential that sits on disk, outlives the
    instance, and appears in no rotation anybody runs.

    ASSERTED ON RESOURCE TYPES AND ON ASSIGNMENTS, NOT ON FILE TEXT, and the
    first draft got that wrong in the way this module keeps warning about: it
    searched the template for the string "AWS::IAM::AccessKey" and failed on the
    template's own comment saying there must never be one. A substring check
    cannot tell a resource from a sentence refusing to create it -- which is the
    same defect as asserting `"head-object" not in script` against a comment
    telling you not to use head-object.
    """
    kinds = {b["Type"] for b in template["Resources"].values()}
    for forbidden in ("AWS::IAM::AccessKey", "AWS::IAM::User", "AWS::IAM::Group"):
        assert forbidden not in kinds, f"the template creates an {forbidden}"

    # An assignment, not a mention: a line telling the operator NOT to set these
    # is correct and must not fail.
    env = read("production.env.example")
    for forbidden in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        assert not re.search(rf"^\s*{forbidden}\s*=", env, re.M), (
            f"{forbidden} is assigned in the committed environment file; the "
            f"instance profile is what supplies credentials"
        )


def test_the_documented_policy_matches_the_one_the_stack_creates() -> None:
    """Two statements of one set of permissions is how they come to disagree.

    README.md 1b reproduces the role's inline policies as the administrator's
    record. The template is the source. This compares the record against the
    thing it records -- by statement id and by action -- so a permission added
    to the template and not to the README fails here rather than silently making
    the inventory the administrator was promised untrue.

    Compared on Sids and actions rather than on whole documents: the ARNs in the
    template are `Fn::Sub` expressions and the ones in the README are resolved
    examples with `<ACCOUNT_ID>` in them, and demanding those match textually
    would force the record to become unreadable to be correct.
    """
    role = _role()
    template_sids = {st.get("Sid") for _, st in _statements(role)}
    assert None not in template_sids, (
        "every statement needs a Sid for the documentation to be checkable"
    )

    readme = read("README.md")
    documented: list[dict] = []
    for block in re.findall(r"```json\n(.*?)```", readme, re.S):
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError as exc:  # pragma: no cover - a real failure
            pytest.fail(f"README.md contains an unparseable json block: {exc}")
        if isinstance(parsed, dict) and "Statement" in parsed:
            documented.extend(
                st for st in parsed["Statement"] if st.get("Action") != "sts:AssumeRole"
            )
    assert documented, "README.md documents no inline policy for the role"

    documented_sids = {st.get("Sid") for st in documented}
    assert documented_sids == template_sids, (
        f"README.md 1b and infrastructure.yaml disagree about which statements "
        f"the role has.\n  only in the template: {sorted(template_sids - documented_sids)}"
        f"\n  only in the README:   {sorted(documented_sids - template_sids)}"
    )

    for statement in documented:
        match = next(st for _, st in _statements(role) if st["Sid"] == statement["Sid"])
        assert set(_as_list(statement["Action"])) == set(_as_list(match["Action"])), (
            f"statement {statement['Sid']} grants different actions in README.md "
            f"than in infrastructure.yaml"
        )


# ---------------------------------------------------------------- the units


def test_uvicorn_binds_loopback_only() -> None:
    unit = read("ramos.service")
    assert "--host 127.0.0.1" in unit
    assert "--host 0.0.0.0" not in unit


def test_uvicorn_does_not_rewrite_the_client_address() -> None:
    """`--proxy-headers` would replace `scope["client"]` from X-Forwarded-For.

    `api/security.py::_client_ip` resolves the caller itself and falls back to
    the socket peer, which its own comment calls "the one address nobody can
    assert". cloudflared sets X-Forwarded-For, so enabling uvicorn's rewrite
    would turn that fallback into an attacker-chosen string -- silently, with
    the application's own logic still looking correct.
    """
    unit = read("ramos.service")
    assert "--no-proxy-headers" in unit
    assert "--forwarded-allow-ips" not in unit


def test_the_service_may_write_only_the_data_directory() -> None:
    unit = read("ramos.service")
    assert "ProtectSystem=strict" in unit
    assert "ReadWritePaths=/var/lib/ramos" in unit
    assert "NoNewPrivileges=yes" in unit
    assert "CapabilityBoundingSet=" in unit


def test_home_points_at_a_directory_the_sandbox_can_read() -> None:
    """REGRESSION, and the first production start died on it.

    libpq resolves its default client-certificate path from `$HOME` before every
    connection and tolerates that file being ABSENT but not UNREADABLE: a
    missing file is ENOENT and it carries on, an unreadable one is EACCES and
    the connection fails. The `ramos` user's passwd home is /home/ramos, which
    does not exist, and ProtectHome=yes masks /home regardless -- so every
    connection was refused with

        /home/ramos/.postgresql/postgresql.crt: Permission denied

    while RDS and TLS were entirely correct (the DSN pins sslmode=verify-full
    and sslrootcert=/etc/ramos/rds-ca.pem, so no client certificate is wanted).

    The repair is one Environment= line, and the three things it must not cost
    are asserted beside it. Fixing this by creating /home/ramos, by dropping
    ProtectHome, or by planting a client certificate would each satisfy a
    narrower test than this one.

    PARSED, NOT GREPPED. The unit explains all of the above in a comment, so the
    words `HOME` and `/home/ramos` both appear in the file as prose -- a
    containment check would pass on the explanation and the "no /home/ramos"
    half would fail on it. Only executable directives are read.
    """
    unit = read("ramos.service")

    section = None
    directives: list[tuple[str, str, str]] = []  # (section, key, value)
    for line in unit.splitlines():
        stripped = line.strip()
        header = re.match(r"^\[(\w+)\]$", stripped)
        if header:
            section = header.group(1)
            continue
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        directives.append((section or "", key.strip(), value.strip()))

    service = [(k, v) for sec, k, v in directives if sec == "Service"]

    home = [v for k, v in service if k == "Environment" and v.startswith("HOME=")]
    assert home == ["HOME=/var/lib/ramos"], (
        f"ramos.service must set Environment=HOME=/var/lib/ramos in [Service]; "
        f"found {home}. Without it systemd derives $HOME from the passwd entry "
        f"(/home/ramos), ProtectHome=yes makes it unreadable, and libpq refuses "
        f"every database connection."
    )

    # The directory has to stay writable and the sandbox has to stay on, or the
    # fix has been paid for with the thing it was protecting.
    assert ("ReadWritePaths", "/var/lib/ramos") in service
    assert ("ProtectHome", "yes") in service
    assert ("ProtectSystem", "strict") in service
    assert ("User", "ramos") in service and ("Group", "ramos") in service

    # Ordering is load-bearing: systemd applies Environment= and EnvironmentFile=
    # in the order written, so a HOME= appearing in production.env would win from
    # above and restore the defect.
    keys = [k for k, _ in service]
    last_env_file = len(keys) - 1 - keys[::-1].index("EnvironmentFile")
    home_at = next(
        i for i, (k, v) in enumerate(service)
        if k == "Environment" and v.startswith("HOME=")
    )
    assert home_at > last_env_file, (
        "Environment=HOME= is written before the EnvironmentFile= lines, so a "
        "HOME= in production.env or /run/ramos/env would silently override it"
    )

    # And nothing anywhere in the deployment may depend on /home/ramos again.
    offenders = []
    for path in sorted(DEPLOY.glob("*")):
        if not path.is_file():
            continue
        executable = "\n".join(
            line for line in path.read_text(encoding="utf-8").splitlines()
            if not line.strip().startswith("#")
        )
        if "/home/ramos" in executable:
            offenders.append(path.name)
    assert not offenders, (
        f"these reintroduce a /home/ramos dependency in executable content: "
        f"{offenders}. The directory does not exist on the instance and "
        f"ProtectHome=yes would hide it if it did."
    )


def test_secrets_are_fetched_by_a_separate_unit_ordered_first() -> None:
    """Not an ExecStartPre.

    systemd computes the environment block once, when the service starts, and
    reads EnvironmentFile= at that moment -- before any ExecStartPre runs. A
    pre-start command that writes the env file writes it too late to be read.
    """
    app = read("ramos.service")
    assert "Requires=ramos-secrets.service" in app
    assert "After=" in app and "ramos-secrets.service" in app
    assert "EnvironmentFile=/run/ramos/env" in app
    assert "ExecStartPre" not in app

    secrets = read("ramos-secrets.service")
    assert "Type=oneshot" in secrets
    assert "RemainAfterExit=yes" in secrets
    # /run is tmpfs, so the values are never in an EBS snapshot.
    assert "RuntimeDirectory=ramos" in secrets


def test_the_committed_environment_file_holds_no_secret() -> None:
    """The three secrets come from SSM. A value here would silently win or lose
    depending on the order of the two EnvironmentFile lines."""
    env = read("production.env.example")
    for key in ("RAMOS_SESSION_SECRET", "DATABASE_URL", "UW_API_KEY"):
        for line in env.splitlines():
            if line.strip().startswith(f"{key}="):
                pytest.fail(f"{key} must not be set in production.env.example")
    # The two that ARE named must be explicitly empty, not merely absent: they
    # name roles the application must never be able to reach.
    assert "RAMOS_BACKUP_URL=\n" in env or env.rstrip().endswith("RAMOS_BACKUP_URL=")
    assert "RAMOS_ALLOWED_HOSTS=" in env


def test_the_tunnel_config_carries_no_credential_and_no_host_override() -> None:
    cfg = read("cloudflared-config.yml")
    assert "http://127.0.0.1:8000" in cfg
    # Overriding the Host header makes every request fail RAMOS_ALLOWED_HOSTS
    # with a 421 that reads like a tunnel fault. Absent, not empty.
    assert not re.search(r"^\s*httpHostHeader:", cfg, re.M)
    # The catch-all must refuse rather than proxy.
    assert "http_status:404" in cfg
    assert "BEGIN " not in cfg and "TunnelSecret" not in cfg


# ------------------------------ what the first real deployment actually broke
#
# Three defects reached the EC2 instance and were repaired by hand there. Each
# one is repaired canonically now; these are the guards that stop them coming
# back. All three share a shape worth naming: NONE of them would have failed a
# test that merely read the file and parsed it.


def test_no_linux_bound_deployment_file_carries_crlf() -> None:
    """REGRESSION. `bootstrap.sh` reached EC2 with CRLF and would not run.

    On Linux a CRLF shell script has a shebang ending in a carriage return, so
    the kernel looks for an interpreter whose name ends in \r and reports
    `bad interpreter: ^M`. Past that, every unquoted word carries a trailing
    \r. The emergency repair was `sed -i 's/\r$//'` on the instance, which
    fixes one copy of one file.

    IT WAS NOT A TRANSFER CORRUPTION. `core.autocrlf` is false, there was no
    .gitattributes, and the artifact is built with `git archive`, which
    reproduces the bytes in the commit. The bytes in the commit were CRLF, in
    every tagged commit back to ramos-pre-aws-rc1.

    READ AS BYTES, AND THAT IS THE ENTIRE POINT. This module's `read()` helper
    uses `Path.read_text()`, whose universal-newline translation turns \r\n
    into \n before any assertion can see it -- so
    `test_every_shell_script_is_strict_and_ascii` was structurally incapable of
    catching this, not merely silent about it. It looked, and the evidence had
    already been erased.
    """
    #: Every deploy/aws file `bootstrap.sh` installs onto the host, or that runs
    #: there. NOT infrastructure.yaml (uploaded to the CloudFormation API from
    #: CloudShell, never on the instance) and NOT README.md (read on the
    #: workstation) -- both are still CRLF deliberately, and .gitattributes says
    #: why.
    on_the_host = sorted(
        [p for p in DEPLOY.glob("*.sh")]
        + [p for p in DEPLOY.glob("*.service")]
        + [DEPLOY / "cloudflared-config.yml",
           DEPLOY / "cloudwatch-agent.json",
           DEPLOY / "production.env.example"]
    )
    assert len(on_the_host) >= 8, f"the file set collapsed to {on_the_host}"

    CRLF = b"\r\n"
    offenders = []
    for path in on_the_host:
        assert path.is_file(), f"{path.name} is missing"
        raw = path.read_bytes()
        if CRLF in raw:
            offenders.append(f"{path.name} ({raw.count(CRLF)} CRLF lines)")
        elif b"\r" in raw:
            offenders.append(f"{path.name} (lone CR)")
    assert not offenders, (
        "these are installed on Ubuntu and carry Windows line endings:\n  "
        + "\n  ".join(offenders)
        + "\n.gitattributes pins them to LF; a file listed here that is CRLF "
          "means the attribute was removed or the file was added outside it."
    )


def test_the_start_limit_directives_are_in_the_unit_section() -> None:
    """REGRESSION, and it was SILENT on a running instance.

    `StartLimitIntervalSec` and `StartLimitBurst` were in [Service]. systemd
    reads them in [Unit] only; in [Service] it logs

        ramos.service:94: Unknown key name 'StartLimitIntervalSec' in section
        'Service', ignoring.

    and carries on. The unit loaded, started, and `Restart=on-failure` worked
    -- so nothing looked wrong, while the rate limit that is supposed to stop
    an endless restart loop simply did not exist. Only `systemd-analyze verify`
    reports it, and only if somebody runs it.

    Confirmed on the instance after the move:
        StartLimitIntervalUSec=1min
        StartLimitBurst=5

    Asserted by PARSING SECTIONS rather than by grepping for the key name: the
    old file contained both directives too, spelled identically. Their presence
    was never the question; only which section they sit in.
    """
    unit = read("ramos.service")

    section = None
    placement: dict[str, str | None] = {}
    for line in unit.splitlines():
        stripped = line.strip()
        header = re.match(r"^\[(\w+)\]$", stripped)
        if header:
            section = header.group(1)
            continue
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in ("StartLimitIntervalSec", "StartLimitBurst"):
            placement[key] = section

    assert placement.get("StartLimitIntervalSec") == "Unit", (
        f"StartLimitIntervalSec is in [{placement.get('StartLimitIntervalSec')}]; "
        f"systemd reads it in [Unit] only and ignores it anywhere else"
    )
    assert placement.get("StartLimitBurst") == "Unit", (
        f"StartLimitBurst is in [{placement.get('StartLimitBurst')}]; "
        f"systemd reads it in [Unit] only and ignores it anywhere else"
    )

    # The semantics, not just the placement: five failures inside sixty seconds.
    assert re.search(r"^StartLimitIntervalSec=60$", unit, re.M)
    assert re.search(r"^StartLimitBurst=5$", unit, re.M)
    # And the restart policy they bound is still there to be bounded.
    assert re.search(r"^Restart=on-failure$", unit, re.M)


def test_the_cloudwatch_agent_config_has_no_comment_keys() -> None:
    """REGRESSION. The agent refused this file during real provisioning.

    It carried its own documentation in arrays under a key named `"//"`, a
    widespread convention for commenting JSON. The CloudWatch agent validates
    against a schema and `//` is not in it, so the agent rejected the
    configuration and the emergency repair was to strip the entries by hand.

    A STRICT-PARSE TEST WOULD NOT HAVE CAUGHT THIS AND STILL WOULD NOT. `"//"`
    is an ordinary, legal JSON string key -- `json.loads` accepted the old file
    without complaint, so a test asserting "the config parses" passes on the
    broken file and on the fixed one alike, and proves nothing. The defect was
    an UNKNOWN KEY, so the assertion has to be about keys.

    The prose that was in those arrays is not lost: it moved to
    `deploy/aws/cloudwatch-agent.md`, which is a file format that has comments.
    """
    raw = (DEPLOY / "cloudwatch-agent.json").read_text(encoding="utf-8")
    config = json.loads(raw)          # still worth asserting; just not sufficient

    def comment_keys(node, path="$"):
        if isinstance(node, dict):
            for key, value in node.items():
                here = f"{path}.{key}"
                if key.strip().startswith("//") or key.strip() in ("#", "_comment"):
                    yield here
                yield from comment_keys(value, here)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                yield from comment_keys(item, f"{path}[{i}]")

    found = list(comment_keys(config))
    assert not found, (
        "the CloudWatch agent validates against a schema and refuses unknown "
        f"keys; these would fail provisioning: {found}"
    )

    # And the operational configuration the comments used to sit beside is
    # still here -- removing a comment must not quietly remove a log stream.
    #
    # THE SET CHANGED ONCE, DELIBERATELY, AND NOT BY LOSING ANYTHING. It was
    # /var/log/syslog plus the SSM agent's log; the agent's own user could read
    # neither, so the log group had zero streams for a whole deployment. Both
    # were replaced by one rsyslog-written file whose group is cwagent. See
    # `test_the_agent_only_tails_files_it_has_permission_to_read` for the
    # permission reasoning; this assertion's job is unchanged -- an edit here
    # must not silently drop a source.
    streams = config["logs"]["logs_collected"]["files"]["collect_list"]
    assert {e["file_path"] for e in streams} == {
        "/var/log/ramos/app.log",
    }, f"a log source was lost: {[e['file_path'] for e in streams]}"
    assert set(config["metrics"]["metrics_collected"]) == {"disk", "mem"}
    assert config["metrics"]["namespace"] == "ramos"
    for name, collected in config["metrics"]["metrics_collected"].items():
        assert collected["metrics_collection_interval"] == 300, (
            f"{name} no longer matches the 300s alarm period in infrastructure.yaml"
        )


# ------------------------------------------------------------------ backups


def test_the_backup_never_passes_enable_row_security() -> None:
    """The documented trap.

    It silences the RLS refusal by dumping only the rows the connecting role
    can see -- none, with no tenant scope -- and exits zero. A file of the right
    shape with no client data, discovered at restore time.
    """
    script = read("backup-logical.sh")
    start = script.index('pg_dump "$URL"')
    # THE END OF THE INVOCATION, NOT THE FIRST "fi" IN IT.
    #
    # This read `invocation.index("fi")`, which is a substring search: it
    # matched the `fi` inside `--file="$dump"`, 128 characters in, and cut the
    # window off there -- one line short of the end of the option list.
    #
    # Measured rather than reasoned about, because the gap is narrower than it
    # first looks and the difference matters. A flag inserted mid-list, after
    # `--no-privileges`, lands inside the surviving 128 characters and the old
    # assertion DID catch it. What it missed was a flag appended at or after
    # `--file=` -- the end of the option list, which is the ordinary place to
    # add one, and the position `2>"$errfile"` makes look like the end of the
    # line. So the guard on the worst failure in this deployment held for one
    # half of its subject and not the other, with nothing to say which.
    #
    # `; then` terminates the shell command itself and appears nowhere inside a
    # flag, so the window is now the whole invocation and only the invocation.
    end = script.index("; then", start)
    invocation = script[start:end]
    assert "--file=" in invocation, (
        "the invocation window no longer reaches the end of the option list, "
        "which is how this assertion was vacuous before"
    )
    assert "--enable-row-security" not in invocation


def test_the_backup_verifies_by_counting_rows_not_tables() -> None:
    """REGRESSION, and the most important assertion in this file.

    The first version counted `TABLE DATA` entries from `pg_restore --list` and
    required 40 of 50. pg_dump emits a TABLE DATA entry for an EMPTY table, so
    that proves nothing about rows -- measured here, a dump pg_dump itself
    reported as failed still listed all 50. It would have passed exactly the
    `--enable-row-security` disaster the script warns about at length.
    """
    script = read("backup-logical.sh")
    assert "pg_restore --data-only" in script, "the archive must be decoded and its rows counted"
    assert "dumped_rows" in script and "live_rows" in script
    # The discredited check must not come back.
    assert "grep -c 'TABLE DATA'" not in script
    assert "-ge 40" not in script


def test_the_backup_witness_is_a_force_rls_table_counted_exactly() -> None:
    """Two properties, each of which made the check vacuous when it was missing.

    A shared table like `price_bar` is not under FORCE RLS, so an RLS-blanked
    dump would still carry all its rows. And `reltuples` is a stale planner
    estimate -- `activity_event` estimates 2,462 rows here and holds zero -- so
    ordering by it picked an EMPTY witness.
    """
    script = read("backup-logical.sh")
    assert "relforcerowsecurity" in script, "the witness must be a table RLS governs"
    assert "query_to_xml" in script, "the witness must be chosen by an exact count"
    assert "ORDER BY c.reltuples" not in script


def test_the_backup_confirms_the_upload_without_needing_read_access() -> None:
    """`head-object` is authorised by s3:GetObject, which the role must not have.

    Asserted on the invocation, not on the file: the script mentions
    `head-object` in a comment explaining why it is not used, and a substring
    check would pass on that comment forever.
    """
    script = read("backup-logical.sh")
    invocations = [
        line for line in script.splitlines()
        if "aws s3api" in line and not line.strip().startswith("#")
    ]
    assert invocations, "the upload is never confirmed"
    assert all("list-objects-v2" in line for line in invocations)
    assert not any("head-object" in line for line in invocations)


def test_the_backup_does_not_run_as_the_application_user() -> None:
    """The BYPASSRLS credential must not be readable by the internet-facing
    process. Otherwise the S3 permission split protects nothing: a compromise
    would skip the backups and open a direct unscoped connection instead."""
    runbook = read("README.md")
    assert "User=ramosbackup" in runbook
    assert "User=ramos\n" not in runbook
    script = read("backup-logical.sh")
    assert "/var/lib/ramos-backups" in script
    assert "/var/lib/ramos/backups" not in script, (
        "a dump under the application's own directory is readable by it"
    )
    boot = read("bootstrap.sh")
    assert "useradd --system --no-create-home --shell /usr/sbin/nologin ramosbackup" in boot
    # Proved on the instance, not assumed.
    assert "sudo -u ramos test -r /var/lib/ramos-backups" in boot


def test_the_backup_client_is_not_older_than_the_server() -> None:
    """pg_dump REFUSES a server whose major version is newer than its own.

    Ubuntu 24.04's repositories stop at postgresql-client-16 and the RDS
    instance is 17, so the distribution package would fail every night from the
    first one.
    """
    boot = read("bootstrap.sh")
    # What is INSTALLED, not what is mentioned. Both scripts explain the v16
    # trap in prose, and a whole-file substring check passes on the explanation
    # -- the same vacuous-assertion trap as `head-object` above.
    code = [
        line for line in boot.splitlines() if not line.strip().startswith("#")
    ]
    installs = "\n".join(code)
    assert "postgresql-client-17" in installs
    assert "postgresql-client-16" not in installs
    assert "apt.postgresql.org" in installs, "client 17 needs the PGDG repository"
    assert "$pg_major" in installs, "the installed version must be read back"


# --------------------------------------------------------------- provenance


def test_every_shell_script_is_strict_and_ascii() -> None:
    """Pure ASCII is a rule inherited from the Windows scripts and it still
    earns its place: a non-ASCII byte in a file edited on Windows and run on
    Linux is a class of bug nobody debugs quickly."""
    scripts = sorted(p.name for p in DEPLOY.glob("*.sh"))
    assert scripts, "no shell scripts found in deploy/aws"
    # Discovered rather than enumerated: a hardcoded list silently stops
    # covering the next script somebody adds, which is how verify-rls-backup.sh
    # shipped outside this check for one commit.
    for name in scripts:
        text = read(name)
        assert "set -euo pipefail" in text, f"{name} is not strict"
        assert text.isascii(), f"{name} contains a non-ASCII character"


def test_the_rls_backup_verifier_cannot_be_satisfied_dishonestly() -> None:
    """N2 is answered by measurement, and the measurement has to be real.

    The script's whole purpose is to prove `ramos_backup` captures protected
    rows. Every cheap way to fake that -- trusting the catalogue flag, trusting
    pg_dump's exit code, counting tables instead of rows, or reaching for
    --enable-row-security -- is what it exists to refuse.
    """
    script = read("verify-rls-backup.sh")

    # It must look at the role's behaviour, not just pg_roles.rolbypassrls.
    assert "rolbypassrls" in script, "the catalogue flag is one of the checks"
    assert "relforcerowsecurity" in script, "the witness must be a table RLS governs"
    assert "pg_restore --data-only" in script, "it must count rows inside the archive"

    # The trap, never in an invocation.
    invocations = [
        line for line in script.splitlines()
        if "pg_dump " in line and not line.strip().startswith("#")
    ]
    assert invocations, "it never actually takes a dump"
    assert not any("--enable-row-security" in line for line in invocations)

    # It must never reach for the two forbidden workarounds. Checked against
    # the SQL it would execute, not against the file: the script *names*
    # `ramos_app` and `NO FORCE ROW LEVEL SECURITY` in the advice it prints
    # about what not to do, and a substring check passes on that advice --
    # the third time that trap has been hit in this file.
    # Every statement this script runs goes through the `q` / `q_soft` helpers
    # or `psql` directly. Judging those lines is the difference between "the
    # script does X" and "the script mentions X" -- and mention it does, at
    # length, in the advice it prints about what not to do.
    sql_lines = [
        line for line in script.splitlines()
        if not line.strip().startswith("#")
        and ("q_soft " in line or line.strip().startswith("q ") or "psql " in line
             or "=$(q " in line or "<<<\"$(q " in line)
    ]
    assert sql_lines, "no SQL-executing lines found; the check would be vacuous"
    sql = "\n".join(sql_lines).upper()
    assert "NO FORCE ROW LEVEL SECURITY" not in sql, "it must never weaken RLS"
    assert "RAMOS_APP" not in sql, "the runtime role must never appear in a statement"
    # The only role it may alter is the backup role.
    for line in sql_lines:
        if "ALTER ROLE" in line.upper():
            assert "ramos_backup" in line, f"alters a role other than ramos_backup: {line.strip()}"

    # And a refusal has to name the supported fallback rather than dead-ending.
    assert "start-export-task" in script


def test_the_documentation_points_at_files_that_exist() -> None:
    doc = (DOCS / "deployment-aws.md").read_text(encoding="utf-8")
    for name in re.findall(r"`deploy/aws/([A-Za-z0-9_.-]+)`", doc):
        assert (DEPLOY / name).is_file(), f"deployment-aws.md names {name}, which does not exist"


def test_the_windows_guide_says_it_is_no_longer_production() -> None:
    """It documents `deploy-elevated.ps1`, which does a one-way REASSIGN OWNED
    BY against an architecture being replaced."""
    doc = (DOCS / "deployment.md").read_text(encoding="utf-8")
    head = doc[:3000]
    assert "no longer the production plan" in head
    assert "deployment-aws.md" in head
    assert "Do not run `scripts/deploy-elevated.ps1`" in head
