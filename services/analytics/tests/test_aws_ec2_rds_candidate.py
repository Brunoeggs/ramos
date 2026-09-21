"""The EC2/RDS deployment candidate, against the account it will actually meet.

`test_aws_deployment.py` asserts the deployment's *security* claims. This module
asserts the corrections made after the preflight read the real AWS environment
and found the candidate describing a different one: it built its own VPC, it
created IAM resources in an account whose operator has no IAM permission, it
named `us-west-2`, it had an instance-type/architecture pair with nothing
keeping the two in step, and an empty `AlarmEmail` produced a CREATE_COMPLETE
stack with no monitoring at all.

Every one of those was a *silent* wrongness in the sense this codebase keeps
finding: the template parsed, the runbook read correctly, and the failure would
have arrived at deploy time -- in two cases after RDS had already been built,
and in one case (the alarms) not at all.

**These are static checks and nothing here has been run against AWS.** They
cannot tell you the stack deploys. What they can do is stop the edits that would
put the candidate back where the preflight found it.

The rule from `test_aws_deployment.py` holds here too: assert on what RUNS --
the template structure, the parameter constraints, the commands in the runbook
-- never on prose describing it. The exceptions are the two requirements that
are *about* the documentation (the region in the runbook, and SSM port
forwarding being the sanctioned interim access), where the document is the
deliverable.

No database, no network. ~1 s.
"""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy" / "aws"
DOCS = ROOT / "docs"

REGION = "us-east-2"
STALE_REGION = "us-west-2"

#: The COMPLETE subnet inventory of the target VPC, read out of AWS rather than
#: reported second-hand -- which is what turns the overlap check below from
#: "does not collide with the three we happen to know about" into "does not
#: collide with anything". subnet-0b2ce6af1b888e1e4 / -0df4eaa300ed0282a /
#: -07260078ae7ef3e14, in us-east-2a/b/c, all auto-assigning public IPv4.
EXISTING_SUBNETS = ("172.31.0.0/20", "172.31.16.0/20", "172.31.32.0/20")
VPC_CIDR = "172.31.0.0/16"


def read(name: str) -> str:
    path = DEPLOY / name
    if not path.is_file():
        pytest.fail(f"deploy/aws/{name} is missing")
    return path.read_text(encoding="utf-8")


def _load() -> dict:
    """The template, with `!Ref`/`!GetAtt` kept as CloudFormation's own long form.

    There is no flattening variant here. `test_aws_deployment.py` has one and
    this module never wants it: nearly every assertion below is about *what a
    value points at*, and a subnet in the wrong VPC is structurally identical to
    one in the right VPC. A parameter nothing calls is a branch nothing tests.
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
    return yaml.load(read("infrastructure.yaml"), Loader)


def _heading_index(readme: str, heading: str) -> int:
    """`str.index` raises ValueError with no context when a heading is renamed.

    Every use of this is on a heading that was already renumbered once in this
    document, so the readable failure is not hypothetical.
    """
    where = readme.find(heading)
    assert where != -1, (
        f"README.md has no heading {heading!r}. It was renamed or renumbered, "
        f"and the assertion that depends on it can no longer be made."
    )
    return where


@pytest.fixture(scope="module")
def template() -> dict:
    return _load()


@pytest.fixture(scope="module")
def types(template: dict) -> dict:
    return {name: body["Type"] for name, body in template["Resources"].items()}


@pytest.fixture(scope="module")
def readme() -> str:
    return read("README.md")


def _ingress_rules(template: dict) -> list[tuple[str, dict]]:
    """Every inbound rule in the template, inline or standalone, with its owner."""
    found: list[tuple[str, dict]] = []
    for name, body in template["Resources"].items():
        # `Properties` is optional in CloudFormation -- several resource types
        # are valid without one -- so a resource added without it must not turn
        # a shape assertion into a KeyError naming an unrelated resource.
        props = body.get("Properties", {})
        if body["Type"] == "AWS::EC2::SecurityGroup":
            for rule in props.get("SecurityGroupIngress", []):
                found.append((name, rule))
        elif body["Type"] == "AWS::EC2::SecurityGroupIngress":
            found.append((name, props))
    return found


# ============================================================ 1. the region


def test_the_runbook_deploys_to_the_accounts_own_region(readme: str) -> None:
    """It said `us-west-2`, and the account's VPC is in `us-east-2`.

    Followed literally, the runbook created the stack in a region where
    `vpc-0d832ea4ad3b12a65` does not exist -- and nothing would have complained
    on the way: the template holds no literal region at all (`${AWS::Region}`
    throughout), so the region is a property of the command and of the shell
    that runs it.

    Asserted over the *commands*, not over the prose. Two mentions of the stale
    region survive deliberately, both explaining what was corrected, and a test
    that banned the string outright would have forced those explanations out --
    which is how a correction stops being legible a year later.
    """
    for flag in re.findall(r"--region\s+(\S+)", readme):
        assert flag == REGION, f"README.md runs a command against {flag}"

    exports = re.findall(r"(?:export\s+)?(AWS_REGION|AWS_DEFAULT_REGION)=(\S+)", readme)
    assert exports, "README.md never pins the region in the shell"
    for name, value in exports:
        assert value == REGION, f"README.md exports {name}={value}"


def test_no_deployment_command_anywhere_still_names_the_stale_region() -> None:
    """The EC2/RDS surface, swept. The Fargate candidate is excluded by name.

    `deploy/aws/fargate/` is a separate, frozen candidate and is out of scope
    for this remediation -- it carries two `us-west-2` references of its own,
    reported rather than edited. Excluding it here is deliberate; silently
    passing because nothing looked would not be.
    """
    surface = [p for p in DEPLOY.rglob("*") if p.is_file() and "fargate" not in p.parts]
    surface.append(DOCS / "deployment-aws.md")
    offenders = []
    for path in surface:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if STALE_REGION not in line:
                continue
            # A command or an assignment, as opposed to a sentence about the
            # change. The first is a defect; the second is the record of it.
            if re.search(r"--region\s+" + STALE_REGION, line) or re.search(
                r"REGION\s*=\s*[\"']?" + STALE_REGION, line
            ):
                offenders.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()}")
    assert not offenders, "stale-region commands survive:\n" + "\n".join(offenders)


# ================================================ 2. the existing VPC is used


def test_the_template_creates_no_vpc_and_no_way_out_of_one(types: dict) -> None:
    """It built its own 10.42.0.0/16 and had no parameter for an existing one.

    Deployed as it stood, that produced a second network beside the firm's own,
    with the application in it, referencing none of the firm's subnets or route
    table -- and CloudFormation would have reported CREATE_COMPLETE.
    """
    forbidden = {
        "AWS::EC2::VPC": "creates a second VPC",
        "AWS::EC2::InternetGateway": "creates its own internet gateway",
        "AWS::EC2::VPCGatewayAttachment": "attaches its own gateway",
        "AWS::EC2::NatGateway": "adds a NAT gateway nothing here needs",
        "AWS::EC2::VPCPeeringConnection": "peers the VPC somewhere",
    }
    for kind, why in forbidden.items():
        offenders = [n for n, t in types.items() if t == kind]
        assert not offenders, f"{offenders} {why}"


def test_the_existing_vpc_and_subnet_arrive_as_typed_parameters(template: dict) -> None:
    params = template["Parameters"]
    assert params["VpcId"]["Type"] == "AWS::EC2::VPC::Id", (
        "VpcId must be typed so a value naming no real VPC is refused during "
        "validation rather than at resource creation"
    )
    assert params["AppSubnetId"]["Type"] == "AWS::EC2::Subnet::Id"
    for name in ("VpcId", "AppSubnetId"):
        assert "Default" not in params[name], (
            f"{name} has a default, which is a silent guess about somebody "
            f"else's network"
        )


def test_everything_the_stack_creates_lands_in_that_one_vpc(template: dict) -> None:
    """A resource that takes a VpcId and gets it from anywhere else is one
    orphaned in a network nothing else in this stack can reach."""
    wanted = {"Ref": "VpcId"}
    for name, body in template["Resources"].items():
        vpc = body.get("Properties", {}).get("VpcId")
        if vpc is None:
            continue
        assert vpc == wanted, f"{name} is built in {vpc}, not the VpcId parameter"

    instance = template["Resources"]["AppInstance"]["Properties"]
    assert instance["SubnetId"] == {"Ref": "AppSubnetId"}


# ============================== 3. IAM is created here again, least privilege
#
# THIS SECTION REVERSES ITSELF, and the reversal is the point rather than an
# embarrassment. The previous revision asserted that the template creates NO IAM
# resource, because the operator had none to create it with and a refused
# `iam:CreateRole` rolls the whole stack back. Temporary administrative access
# has since been granted. The constraint is gone, so the assertion built on it
# is gone, and what replaces it is stricter: not "no IAM" but "exactly this IAM,
# and nothing it must never have".


def _role(template: dict) -> dict:
    roles = [
        (n, b) for n, b in template["Resources"].items()
        if b["Type"] == "AWS::IAM::Role"
    ]
    assert len(roles) == 1, f"expected exactly one IAM role, found {roles}"
    return roles[0][1]["Properties"]


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _role_actions(role: dict) -> set:
    out = set()
    for policy in role.get("Policies", []):
        for statement in policy["PolicyDocument"]["Statement"]:
            assert "Action" in statement, (
                f"a statement in {policy['PolicyName']} uses NotAction, which "
                f"means the opposite of what these checks assume: {statement}"
            )
            out.update(_as_list(statement["Action"]))
    return out


def test_the_template_creates_exactly_the_intended_iam_resources(types: dict) -> None:
    """One role and one instance profile. Not two, and nothing else.

    "Exactly" rather than "at least": an extra role, a user, a group or a second
    profile appearing in this stack is the shape an accidental privilege grant
    takes, and it would pass every other assertion in this section because those
    all reason about the ONE role they find.
    """
    iam = {n: t for n, t in types.items() if t.startswith("AWS::IAM::")}
    assert iam == {
        "InstanceRole": "AWS::IAM::Role",
        "InstanceProfile": "AWS::IAM::InstanceProfile",
    }, f"the stack's IAM resources are not the two intended ones: {iam}"


def test_the_role_and_profile_are_named_so_an_inventory_can_name_them(
    template: dict,
) -> None:
    """The administrator asked for documentation of what was created.

    `ramos-instance` is an answer; `ramos-production-InstanceRole-1QK2J9XYZABC`
    is a thing you have to go and look up. Explicit names are also what makes
    `CAPABILITY_NAMED_IAM` necessary rather than the narrower `CAPABILITY_IAM`,
    and that trade is taken deliberately -- see the deploy-command test below.
    """
    role = _role(template)
    assert "RoleName" in role, "the role has a generated name, which no inventory can cite"
    profile = template["Resources"]["InstanceProfile"]["Properties"]
    assert "InstanceProfileName" in profile
    assert profile["Roles"] == [{"Ref": "InstanceRole"}], (
        f"the instance profile carries {profile['Roles']} rather than this "
        f"stack's own role"
    )


def test_the_instance_uses_the_profile_this_stack_creates(template: dict) -> None:
    instance = template["Resources"]["AppInstance"]["Properties"]
    assert instance["IamInstanceProfile"] == {"Ref": "InstanceProfile"}
    assert "ExistingInstanceProfileName" not in template["Parameters"], (
        "the parameter for consuming an administrator-made profile is still "
        "here alongside a stack that makes its own -- two sources for one thing"
    )


def test_the_role_grants_only_what_the_application_actually_needs(
    template: dict,
) -> None:
    """Least privilege as an allow-list, not as a vibe.

    Every action the role carries must be one of these. A new action added to
    the template fails here until somebody writes it down, which is the point:
    the failure asks "does the application actually need this?" at the moment
    the answer is still known.
    """
    permitted = {
        # Singular only. The plural was granted and never called -- see the
        # template. Batching the three reads into one GetParameters call is a
        # reasonable change and it belongs in this set when it happens, not
        # before.
        "ssm:GetParameter",                           # its own secrets
        "kms:Decrypt",                                # to read them via ssm, and
                                                      # to complete a multipart
                                                      # SSE-KMS upload via s3;
                                                      # BOTH are ViaService-bound
        "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams",
        "cloudwatch:PutMetricData",
        # The secondary logical backup, and exactly what backup-logical.sh
        # calls. s3:GetObject and s3:DeleteObject are NOT here and must never
        # be: an instance that can read its own backups is an instance an
        # attacker reads every tenant's rows from without touching the database.
        "s3:PutObject",                               # postgres/* only
        # Cleanup of a FAILED multipart upload -- it discards the parts of a
        # transfer that never completed and has NO effect on an object that
        # exists. Deleting a finished backup needs s3:DeleteObject or
        # s3:DeleteObjectVersion, neither of which is granted. Same postgres/*
        # object resource as PutObject; deliberately not on the bucket-level
        # ListBucket statement.
        "s3:AbortMultipartUpload",                    # postgres/* only
        "s3:ListBucket",                              # to confirm the upload's size
        "kms:GenerateDataKey",                        # to encrypt it
    }
    granted = _role_actions(_role(template))
    assert granted <= permitted, (
        f"the instance role grants actions nothing has justified: "
        f"{sorted(granted - permitted)}"
    )
    assert "ssm:GetParameter" in granted, "the role cannot read its own secrets"


def test_the_role_has_no_iam_administration_capability(template: dict) -> None:
    """It cannot create a role, attach a policy, pass a role, or touch its own.

    Absence rather than an explicit Deny -- a Deny on a role that grants nothing
    of the kind reads as a control and defends nothing the absence does not.
    This test is what makes the absence a control instead of an oversight.
    """
    role = _role(template)
    granted = _role_actions(role)
    for forbidden in (
        "iam:CreateRole", "iam:CreatePolicy", "iam:PassRole",
        "iam:AttachRolePolicy", "iam:PutRolePolicy", "iam:UpdateAssumeRolePolicy",
        "iam:*", "sts:AssumeRole", "*",
    ):
        assert forbidden not in granted, f"the instance role grants {forbidden}"
    assert not any(a.startswith(("iam:", "sts:", "organizations:")) for a in granted)

    managed = json.dumps(_as_list(role.get("ManagedPolicyArns", [])))
    for forbidden in ("AdministratorAccess", "IAMFullAccess", "PowerUserAccess"):
        assert forbidden not in managed, f"the role attaches {forbidden}"


def test_session_manager_access_survives_the_rewrite(template: dict) -> None:
    """AmazonSSMManagedInstanceCore is what makes Session Manager work with no
    SSH key, no open port and no bastion -- and with the app security group at
    zero inbound and no key pair on the instance, it is the ONLY way in.

    Named explicitly because the administrator asked for the managed policies to
    be documented, and because losing it would strand the instance completely.
    """
    managed = json.dumps(_as_list(_role(template).get("ManagedPolicyArns", [])))
    assert "AmazonSSMManagedInstanceCore" in managed, (
        "without this the instance cannot be reached at all: no inbound rule, "
        "no key pair, no Session Manager"
    )
    assert managed.count("policy/") == 1, (
        f"more than one AWS-managed policy is attached: {managed}"
    )


def test_no_permanent_access_key_is_created_or_required(template: dict) -> None:
    """Short-lived credentials from the instance profile over IMDSv2.

    Asserted on resource TYPES and on assignments rather than on file text: a
    substring search for "AWS::IAM::AccessKey" matches the template's own
    comment saying there must never be one, which is the same defect as
    asserting against a comment that says not to do the thing.
    """
    kinds = {b["Type"] for b in template["Resources"].values()}
    for forbidden in ("AWS::IAM::AccessKey", "AWS::IAM::User", "AWS::IAM::Group"):
        assert forbidden not in kinds, f"the template creates an {forbidden}"

    env = read("production.env.example")
    for forbidden in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        assert not re.search(rf"^\s*{forbidden}\s*=", env, re.M), (
            f"{forbidden} is assigned in the committed environment file"
        )

    # And IMDSv2 is what makes the profile's credentials unreachable to an SSRF.
    options = template["Resources"]["AppInstance"]["Properties"]["MetadataOptions"]
    assert options["HttpTokens"] == "required"
    assert options["HttpPutResponseHopLimit"] == 1


def test_the_deploy_command_acknowledges_named_iam_deliberately(readme: str) -> None:
    """The flag is back, and it is back for a stated reason.

    Neither capability GRANTS anything -- both are acknowledgements that the
    stack contains IAM resources, and CloudFormation refuses without the right
    one purely so nobody creates them by accident. `CAPABILITY_NAMED_IAM` is the
    wider of the two and is required because this template names its role, which
    is what lets an inventory cite it.

    The `ExistingInstanceProfileName=` override must be gone from the command:
    left behind, the deploy fails on an unknown parameter.
    """
    deploys = [
        block
        for block in re.findall(r"```bash\n(.*?)```", readme, re.S)
        if "cloudformation deploy" in block
    ]
    assert deploys, "README.md contains no deploy command"
    for block in deploys:
        assert "--capabilities CAPABILITY_NAMED_IAM" in block, (
            "the template names its IAM resources, so the deploy fails without "
            "this flag -- and the runbook would be leading the operator into "
            "that failure"
        )
        assert "ExistingInstanceProfileName=" not in block, (
            "the deploy command still passes a parameter the template no longer "
            "has, which fails validation"
        )
    # A third assertion stood here and could not fail: `"CAPABILITY_IAM`" not in
    # readme or "NAMED_IAM" in readme` -- and "NAMED_IAM" appears throughout the
    # file, so the right-hand side was always true whatever the left said.
    # Deleted rather than repaired. The two assertions around it already cover
    # the requirement, and a third that cannot fail is worse than no third,
    # because it reads like coverage.

    # The reason is written down, because a capability flag that appears
    # with no explanation is one somebody widens further to get past an error.
    # One string, not an `or`. "acknowledgements, not grants" CONTAINS
    # "not grants", so the left disjunct could never be the deciding one and the
    # `or` only obscured which of the two was load-bearing.
    assert "not grants" in readme, (
        "README.md does not say what the capability flag is and is not, and a "
        "flag with no explanation is one somebody widens to get past an error"
    )


# =========================================== 4, 5, 13. what may connect inward


def test_the_application_security_group_still_has_no_inbound_rule(
    template: dict,
) -> None:
    """Restated from `test_aws_deployment.py` deliberately, and the reason is
    this remediation specifically: Cloudflare is not approved, there is no
    tunnel, and the temptation to open port 8000 "just to look at it" is
    exactly what §11a exists to answer. A rule added for a demo is a rule that
    is still there next month."""
    props = template["Resources"]["AppSecurityGroup"]["Properties"]
    assert "SecurityGroupIngress" not in props, (
        "the application security group has an inbound rule"
    )


def test_the_only_inbound_rule_in_the_stack_is_the_database_from_the_app(
    template: dict,
) -> None:
    """Swept over the whole template rather than read off one resource.

    A standalone `AWS::EC2::SecurityGroupIngress` is a rule too, and it is the
    form a later "temporary" addition would most naturally take -- it needs no
    edit to either group.
    """
    rules = _ingress_rules(template)
    assert len(rules) == 1, f"expected exactly one inbound rule, found {rules}"

    owner, rule = rules[0]
    assert owner == "DBSecurityGroup"
    assert rule["IpProtocol"] == "tcp"
    assert rule["FromPort"] == rule["ToPort"] == 5432
    assert "AppSecurityGroup" in json.dumps(rule["SourceSecurityGroupId"])
    assert "CidrIp" not in rule and "CidrIpv6" not in rule, (
        "the database is reachable from a CIDR"
    )


def test_no_interim_ssh_http_or_uvicorn_port_is_open(template: dict) -> None:
    """The four ports a demo reaches for, none of which may be inbound here.

    8000 in particular: uvicorn binds 127.0.0.1, so an inbound rule alone would
    not even work -- somebody opening one would then rebind the process, and
    `RAMOS_CLIENT_IP_HEADER=cf-connecting-ip` would become attacker-controlled,
    deleting the per-source login throttle silently. SSM port forwarding, which
    §11a documents, needs none of that.
    """
    for owner, rule in _ingress_rules(template):
        # `IpProtocol: -1` means EVERY protocol and EVERY port, and it carries
        # no FromPort/ToPort at all -- so a port comparison would read None and
        # raise rather than fail. It is also the single widest rule expressible.
        assert str(rule.get("IpProtocol")) != "-1", (
            f"{owner} has an all-protocols inbound rule"
        )
        low, high = rule.get("FromPort"), rule.get("ToPort")
        assert low is not None and high is not None, (
            f"{owner} has an inbound rule with no port range: {rule}"
        )
        for port in (22, 80, 443, 8000):
            assert not (low <= port <= high), (
                f"{owner} exposes port {port} inbound"
            )
    assert "KeyName" not in template["Resources"]["AppInstance"]["Properties"], (
        "an instance with a key pair can be reached by SSH the moment a rule is "
        "added by mistake; its absence is a second control"
    )


def test_no_security_group_description_exceeds_the_ec2_limit(template: dict) -> None:
    """255 characters is a HARD EC2 LIMIT, and this template was over it.

    `AppSecurityGroup`'s `GroupDescription` was 257 characters -- at the freeze,
    and through a preflight that read this template closely.
    `CreateSecurityGroup` refuses a longer one, so the group failed and took the
    stack with it: on a template that parses, resolves every reference and
    reviews clean. Nothing a person reads a YAML file for catches a
    two-character overflow in a paragraph of prose; a machine counting
    characters catches it every time.

    Checked for every security group rather than for the one that was wrong. The
    descriptions in this file are paragraphs, and a paragraph edited to explain
    one more thing is how the next one crosses the line.
    """
    groups = [
        (n, b) for n, b in template["Resources"].items()
        if b["Type"] == "AWS::EC2::SecurityGroup"
    ]
    assert groups, "no security group found, so this asserted nothing"
    for name, body in groups:
        description = body["Properties"]["GroupDescription"]
        assert isinstance(description, str), (
            f"{name}'s GroupDescription is not a plain string: {description!r}"
        )
        assert 0 < len(description) <= 255, (
            f"{name}'s GroupDescription is {len(description)} characters. EC2 "
            f"caps it at 255 and CreateSecurityGroup refuses a longer one, so "
            f"this fails at deploy time and rolls the stack back."
        )


# =========================================== 6, 7, 8. the database is private


def test_the_database_is_not_publicly_accessible(template: dict) -> None:
    db = template["Resources"]["Database"]["Properties"]
    assert db["PubliclyAccessible"] is False
    assert db["StorageEncrypted"] is True
    assert db["DeletionProtection"] is True
    assert db["BackupRetentionPeriod"] == {"Ref": "DBBackupRetentionDays"}
    assert template["Parameters"]["DBBackupRetentionDays"]["MinValue"] >= 1, (
        "automated backups are the phase-1 backup mechanism now that S3 is "
        "deferred; a retention of 0 disables them"
    )


def test_the_database_subnets_have_no_route_to_anywhere(template: dict) -> None:
    """The second of the two controls, and the one a console edit cannot undo.

    `PubliclyAccessible: false` alone is genuinely sufficient. It is also then
    the ONLY control, and the stated posture is two independent ones -- which
    was the preflight's objection to reusing the existing subnets, every one of
    which is on a route table carrying 0.0.0.0/0 to the internet gateway.
    """
    routes = [n for n, b in template["Resources"].items() if b["Type"] == "AWS::EC2::Route"]
    assert not routes, f"{routes}: the database route table must have no routes"

    group = template["Resources"]["DBSubnetGroup"]["Properties"]["SubnetIds"]
    assert group == [{"Ref": "DbSubnetA"}, {"Ref": "DbSubnetB"}], (
        f"the DB subnet group uses {group} rather than the two subnets this "
        f"stack created with no default route"
    )


def test_both_database_subnets_are_explicitly_associated_with_that_table(
    template: dict,
) -> None:
    """AND THE ABSENCE OF THIS WOULD BE SILENT.

    A new subnet that is not explicitly associated with a route table is
    IMPLICITLY associated with the VPC's MAIN route table -- which here carries
    the internet-gateway default route. Forget the associations and the result
    is two subnets that are private in their name, private in their tags, and
    public in their routing, with nothing in the console saying so.
    """
    associated = {}
    for name, body in template["Resources"].items():
        if body["Type"] != "AWS::EC2::SubnetRouteTableAssociation":
            continue
        props = body["Properties"]
        associated[json.dumps(props["SubnetId"])] = props["RouteTableId"]

    for subnet in ("DbSubnetA", "DbSubnetB"):
        key = json.dumps({"Ref": subnet})
        assert key in associated, (
            f"{subnet} has no route table association, so it inherits the VPC's "
            f"main route table and its 0.0.0.0/0 route"
        )
        assert associated[key] == {"Ref": "DbRouteTable"}


def test_the_database_subnets_do_not_auto_assign_a_public_address(
    template: dict,
) -> None:
    """Explicit, although false is also the default. This is the one property
    whose wrong value puts a routable address on a database subnet, and an
    inherited default is not a decision anyone can point at in a review."""
    for subnet in ("DbSubnetA", "DbSubnetB"):
        props = template["Resources"][subnet]["Properties"]
        assert props["MapPublicIpOnLaunch"] is False, (
            f"{subnet} does not explicitly refuse public IPv4 on launch"
        )


def test_the_two_new_subnets_are_in_different_zones(template: dict) -> None:
    """An RDS DB subnet group needs two availability zones even for a Single-AZ
    instance, and RDS refuses the group outright if both subnets share one."""
    a = template["Resources"]["DbSubnetA"]["Properties"]["AvailabilityZone"]
    b = template["Resources"]["DbSubnetB"]["Properties"]["AvailabilityZone"]
    assert a == {"Ref": "DbSubnetAAz"} and b == {"Ref": "DbSubnetBAz"}
    for name in ("DbSubnetAAz", "DbSubnetBAz"):
        param = template["Parameters"][name]
        assert param["Type"] == "AWS::EC2::AvailabilityZone::Name"
        assert "Default" not in param, (
            f"{name} has a default, which either hardcodes a region into the "
            f"template or silently puts the database a zone away from the instance"
        )


def test_the_default_database_cidrs_do_not_overlap_what_was_reported(
    template: dict,
) -> None:
    """Computed, not asserted -- and it is deliberately only half the check.

    What this proves: the defaults are inside the VPC and clear of the three
    subnets `describe-subnets` reported. What it CANNOT prove is that nothing
    else occupies them, because nothing was inspected beyond those three. That
    residual is an explicit assumption, recorded in the template and in
    README.md 1a with the command that settles it -- and it fails loudly
    (`InvalidSubnet.Conflict`) rather than silently if it is wrong.
    """
    vpc = ipaddress.ip_network(VPC_CIDR)
    existing = [ipaddress.ip_network(c) for c in EXISTING_SUBNETS]
    new = [
        ipaddress.ip_network(template["Parameters"][p]["Default"])
        for p in ("DbSubnetACidr", "DbSubnetBCidr")
    ]

    for block in new:
        assert block.subnet_of(vpc), f"{block} is outside the VPC {vpc}"
        for other in existing:
            assert not block.overlaps(other), f"{block} overlaps existing {other}"

    assert not new[0].overlaps(new[1]), "the two database subnets overlap each other"

    # Above the highest reported subnet. A default VPC allocates consecutive
    # /20s from the base of the range, one per AZ, so its growth runs upward
    # from 172.31.48.0 -- and picking from the top is what keeps these clear of
    # it. A default below the existing subnets would sit in the middle of that.
    highest = max(int(o.broadcast_address) for o in existing)
    for block in new:
        assert int(block.network_address) > highest, (
            f"{block} is not above the reported subnets, so a new default subnet "
            f"could be allocated into it"
        )


# ============================================= 9. architecture cannot mismatch


def test_there_is_no_second_parameter_to_disagree_about_architecture(
    template: dict,
) -> None:
    """`UseArm` defaulted to "true" beside an `InstanceType` defaulting to
    `t4g.medium`, with a description saying the two "must agree" and nothing
    enforcing it. Change one and CloudFormation hands an arm64 AMI to an x86
    instance type -- refused by RunInstances, at the END of a stack that already
    contains a database."""
    assert "UseArm" not in template["Parameters"], (
        "the architecture is stated twice again; the two can now disagree"
    )
    assert template["Parameters"]["InstanceType"]["Default"] == "t3.medium"


def test_every_allowed_instance_type_is_classified(template: dict) -> None:
    """The defect one level down, and the reason this test exists at all.

    `IsArm` lists the ARM families explicitly. Add `m7g.large` to
    `AllowedValues` and forget the condition and it silently receives the x86
    AMI -- the same failure the removed parameter used to cause, wearing a
    different shape. Classification is checked against the family prefix, which
    is a fact about AWS naming rather than a restatement of the condition.
    """
    allowed = template["Parameters"]["InstanceType"]["AllowedValues"]
    arm = {c["Fn::Equals"][1] for c in template["Conditions"]["IsArm"]["Fn::Or"]}

    assert arm <= set(allowed), (
        f"IsArm classifies {sorted(arm - set(allowed))}, which InstanceType does "
        f"not allow -- a condition arm nothing can reach"
    )
    for value in allowed:
        family = value.split(".")[0]
        # AWS names a Graviton family by putting `g` in the letters AFTER the
        # generation number: t4g, m6g, m6gd, c7gn, r8g. Reading the last
        # character instead gets m6gd and c7gn wrong, and both are ARM.
        suffix = re.sub(r"^[a-z]+\d+", "", family)
        family_is_arm = "g" in suffix
        assert (value in arm) is family_is_arm, (
            f"{value} is {'not ' if family_is_arm else ''}classified as ARM by "
            f"IsArm, which contradicts its instance family"
        )


def test_the_ami_is_chosen_by_that_condition_alone(template: dict) -> None:
    image = template["Resources"]["AppInstance"]["Properties"]["ImageId"]
    assert image == {
        "Fn::If": ["IsArm", {"Ref": "LatestAmiIdArm"}, {"Ref": "LatestAmiIdX86"}]
    }, f"the AMI is selected some other way: {image}"


# ============================== 10. S3: deferred through phase 1, now restored


def test_the_stack_creates_one_s3_bucket_and_it_is_the_backup_bucket(
    types: dict,
) -> None:
    """`test_phase_one_provisioning_creates_no_s3_resource` WAS HERE.

    It was right while there was no bucket, and it is deliberately replaced
    rather than relaxed: a prohibition satisfied by the absence of a whole
    feature says nothing once the feature exists, and leaving it to pass on a
    technicality would be worse than rewriting it. What has to survive the
    change is the narrower property -- exactly ONE bucket, and it is the
    logical-backup one. A second bucket appearing in this template is the thing
    to catch, because the transit bucket of README 4b is supposed to be created
    by hand and DELETED in 4d.

    The hazard the deferral was about has not gone away and is not re-asserted
    here because it cannot be: a deterministic name plus `DeletionPolicy:
    Retain` still means a rolled-back stack operation orphans the bucket and
    the retry fails on "bucket already exists". That is now a documented
    recovery (README 12) rather than a reason to have no bucket, because the
    alternative -- `DeletionPolicy: Delete` -- destroys every backup the moment
    anybody deletes the stack.
    """
    buckets = [n for n, t in types.items() if t == "AWS::S3::Bucket"]
    assert buckets == ["BackupBucket"], (
        f"expected exactly one bucket, BackupBucket; found {buckets}"
    )
    policies = [n for n, t in types.items() if t == "AWS::S3::BucketPolicy"]
    assert policies == ["BackupBucketPolicy"], (
        f"the backup bucket has no bucket policy, so nothing requires TLS or the "
        f"right KMS key: {policies}"
    )


def test_the_backup_bucket_is_retained_when_the_stack_goes(template: dict) -> None:
    """The half of the rollback trade-off that is not negotiable."""
    bucket = template["Resources"]["BackupBucket"]
    assert bucket.get("DeletionPolicy") == "Retain", (
        "deleting the stack would destroy every backup it has ever taken"
    )
    assert bucket.get("UpdateReplacePolicy") == "Retain"


def test_the_bucket_output_names_a_resource_that_exists(template: dict) -> None:
    """`test_no_output_promises_a_bucket_that_does_not_exist` inverted, and for
    the reason that test existed: an output naming a bucket and a bucket are two
    things, and the failure mode either way round is an operator putting a name
    into /etc/ramos/backup.env that nothing answers to."""
    outputs = template["Outputs"]
    assert "BackupBucketName" in outputs, (
        "the runbook tells an operator to read the bucket name from this output"
    )
    assert outputs["BackupBucketName"]["Value"] == {"Ref": "BackupBucket"}, (
        f"the output is a literal or points elsewhere: "
        f"{outputs['BackupBucketName']['Value']!r}"
    )


def test_the_backup_tooling_is_preserved_rather_than_deleted() -> None:
    """Deferred is not abandoned. These are the secondary, portable backup --
    the one thing a snapshot cannot give, since a snapshot can only ever become
    another RDS instance in the same account -- and they are wanted later."""
    for name in ("backup-logical.sh", "verify-rls-backup.sh"):
        assert (DEPLOY / name).is_file(), f"{name} was deleted rather than deferred"


def test_the_runbook_carries_both_halves_of_the_backup_change(readme: str) -> None:
    """All three or none, and this is the "all three".

    This test used to require the words "PHASE 2" and read as a record of what
    turning backups on WOULD take. It is now a check that all of it actually
    arrived: the bucket, the grant, and the BYPASSRLS role. Two of the three
    gives a nightly job that fails on its first upload -- or, with
    `--enable-row-security`, one that appears to succeed and produces an archive
    with no client data in it.
    """
    assert "s3:PutObject" in readme
    assert "BYPASSRLS" in readme
    assert "ramos-backup.timer" in readme, (
        "the runbook never tells an operator to enable the schedule, so the "
        "backup would be a unit nobody runs"
    )
    assert "pg_dump --enable-row-security" in readme, (
        "the runbook must keep naming the trap; the moment somebody re-derives "
        "this procedure from scratch is exactly when it bites"
    )
    # The deferral is over and the runbook must not still read as pending.
    assert "PHASE 2 and is not part of this deployment" not in readme, (
        "the runbook still defers the backup section that this template now "
        "implements, which sends an operator past a step they need"
    )


# ================= 11, 12. Cloudflare approved, SSM before and after the tunnel


def test_the_runbook_records_cloudflare_as_approved(readme: str) -> None:
    """This REVERSES its own previous assertion, on an administrator decision.

    It used to require the words "CLOUDFLARE APPROVAL IS STILL PENDING", because
    a runbook that read as actionable was one somebody would follow into
    creating a tunnel. Approval has arrived. A runbook that still says pending
    is now the defect: it sends an operator looking for a permission they
    already have, and it makes every other statement in the file suspect.
    """
    assert "STILL PENDING" not in readme.upper(), (
        "the runbook still says Cloudflare approval is pending. It is approved."
    )
    assert "CLOUDFLARE ACCESS AND CLOUDFLARE TUNNEL ARE APPROVED" in readme

    # The ingress chain, so the approval is recorded as a design and not just as
    # a permission somebody remembers being granted.
    for hop in ("Entra ID", "Cloudflare Access", "Cloudflare Tunnel", "127.0.0.1:8000"):
        assert hop in readme, f"the documented ingress path omits {hop}"


def test_approval_did_not_move_the_tunnel_earlier_in_the_order(readme: str) -> None:
    """The ordering trap approval makes MORE likely, not less.

    With the wait gone, the temptation is to do the interesting step first. Both
    orderings that matter are load-bearing: Access before the tunnel, or the
    application is reachable by anyone who resolves the name behind nothing but
    Ramos's own login, which has no MFA -- and the application verified before
    either, or the tunnel points at something nobody has checked.
    """
    start = _heading_index(readme, "### 11. Start")
    access = _heading_index(readme, "### 8. Cloudflare Access")
    tunnel = _heading_index(readme, "### 9. The tunnel")
    assert access < tunnel, "the tunnel section precedes the Access section"

    # Sections 8 and 9 sit before 11 in the file, so the runbook has to say in
    # words that they are done after it. Asserted because the numbering alone
    # says the opposite.
    tail = readme[tunnel : tunnel + 700]
    assert "11a" in tail, (
        "§9 does not point at §11a, so nothing tells the operator the "
        "application is verified before the tunnel is created -- and §9's own "
        "number says it comes first"
    )
    assert start > tunnel, (
        "§11 no longer follows §9 in the file, so the ordering note in §9 is "
        "describing a layout that has changed"
    )


def test_ssm_port_forwarding_survives_the_approval(readme: str) -> None:
    """Asserted on the invocation, not on a sentence about it.

    The document is the deliverable for this requirement, but a heading saying
    "use port forwarding" without the command is a step nobody can follow, and
    the thing they do instead is open an inbound rule.

    It was written as the INTERIM access while Cloudflare was pending. It is not
    interim: uvicorn binds loopback and the security group has no inbound rule,
    permanently, so this stays the only way to reach the application from a
    workstation without going through Cloudflare -- which is exactly what you
    want when you are diagnosing Cloudflare.
    """
    assert "### 11a." in readme, "there is no interim-access section"

    # And every pointer at it resolves. This shipped broken once: the banner at
    # the top of the file said "§9a" while the section was written as 11a, so
    # the one sentence directing an operator away from opening an inbound rule
    # sent them to a section that did not exist. A renumbered heading with the
    # references left behind is the ordinary way that happens.
    # `###` AND `####`: the Cloudflare steps are subsections (8a, 8a-bis, 8b),
    # and a heading depth this did not look at is a heading it would report as
    # missing -- which is a test failing for a reason that is not the defect.
    headings = set(re.findall(r"^#{3,4} (\d+[a-z]?)", readme, re.M))
    assert "11a" in headings

    # The lookahead skips "§4 of the architecture doc" and "§7 of the ...",
    # which point at docs/deployment-aws.md rather than at this file. What it
    # does NOT catch is `docs/deployment.md §4 specifies`, where the reference
    # is to another document and the number happens also to be a heading here.
    # That one passes for the wrong reason. Stated rather than papered over:
    # the check is a guard against renumbering, not a link checker.
    for ref in re.findall(r"§(\d+[a-z]?)\b(?!\s+of)", readme):
        assert ref in headings, (
            f"README.md points at §{ref}, which is not a heading in it. "
            f"Headings are {sorted(headings)}"
        )

    blocks = re.findall(r"```bash\n(.*?)```", readme, re.S)
    forwarding = [
        b for b in blocks if "AWS-StartPortForwardingSession" in b
    ]
    assert forwarding, (
        "README.md documents no `aws ssm start-session "
        "--document-name AWS-StartPortForwardingSession` invocation"
    )
    command = forwarding[0]
    assert "start-session" in command
    assert "portNumber" in command and "8000" in command


def test_the_interim_path_opens_nothing_and_says_why(readme: str) -> None:
    """The dangerous alternative is undocumented rather than obviously wrong.

    `RAMOS_CLIENT_IP_HEADER=cf-connecting-ip` is safe only because nothing but
    the tunnel can reach uvicorn. Open an inbound rule for a demo and that
    header becomes attacker-controlled, and the per-source login throttle stops
    existing -- silently, with no fault logged and no page looking different.
    """
    start = _heading_index(readme, "### 11a.")
    section = readme[start : _heading_index(readme, "### 12.")]
    assert section, "§11a and §12 are out of order, so the section is empty"
    assert "cf-connecting-ip" in section
    assert "throttle" in section

    assert "authorize-security-group-ingress" not in readme, (
        "the runbook contains a command that opens an inbound rule"
    )

    # And the interim path must not have quietly moved the listener either.
    unit = read("ramos.service")
    assert "--host 127.0.0.1" in unit, "uvicorn no longer binds loopback"
    assert "--no-proxy-headers" in unit, (
        "uvicorn would rewrite the client address from X-Forwarded-For, which "
        "is the same control the inbound-rule warning is about"
    )


# ===================================== 14, 15. the database contract is intact


def test_the_engine_version_is_the_exact_verified_minor(template: dict) -> None:
    """`17.11`, pinned, and the pin replaced an argument with a measurement.

    It was `"17"` -- major only -- because RDS offers different minors in each
    region and retires them, so an exact pin is a deploy that works in one
    region and fails in another. That reasoning is right while you do not know
    the region's minors. `describe-db-engine-versions` was run against this
    account in us-east-2 and returned 17.5 through 17.11, so it no longer
    applies.

    17.11 rather than "whatever is newest" because 17.11 is what the
    development machine runs: the 13 migrations, the 32 FORCE RLS tables,
    `ramos_tenant()` and every policy are proven against this precise server
    version rather than against whichever minor RDS would have defaulted to.

    Asserted as a STRING equality against the exact value, not as a prefix
    match. `startswith("17")` would pass for 17.5 and for a 17.4 nobody
    verified, which is the whole thing this pin exists to prevent.
    """
    db = template["Resources"]["Database"]["Properties"]
    assert db["Engine"] == "postgres"
    assert str(db["EngineVersion"]) == "17.11", (
        f"EngineVersion is {db['EngineVersion']!r}; the verified and approved "
        f"target is exactly 17.11"
    )


def test_the_major_version_and_forced_tls_are_unchanged(template: dict) -> None:
    """Pinning a minor must not have moved anything else.

    The parameter group family is the one that would fail loudest and latest: a
    `postgres17` family against a non-17 engine is refused by RDS at create
    time, after the subnet group and the security groups exist.
    """
    db = template["Resources"]["Database"]["Properties"]
    assert str(db["EngineVersion"]).split(".")[0] == "17"
    assert "MasterUserPassword" not in db
    assert db["ManageMasterUserPassword"] is True

    group = template["Resources"]["DBParameterGroup"]["Properties"]
    assert group["Family"] == "postgres17", (
        "the parameter group family and the engine version must agree on the "
        "major, or RDS refuses the instance"
    )
    assert group["Parameters"]["rds.force_ssl"] == "1"


def test_no_rds_proxy_or_transaction_pooler_is_introduced(types: dict) -> None:
    """This one is not a preference. Under transaction-mode pooling the failure
    is not an error -- it is a silent cross-tenant read.

    `db/engine.py` sets the tenant GUC SESSION-scoped and relies on it across
    commits; the transaction-scoped version was tried and reverted, because
    Postgres discards transaction-locals at every commit and the first
    mid-session commit silently unscoped the connection. A proxy that hands the
    same backend to a different logical session between transactions is that
    same failure with one tenant's rows visible to another.
    """
    offenders = [n for n, t in types.items() if "DBProxy" in t]
    assert not offenders, f"{offenders}: see docs/deployment-aws.md N-series"


def test_the_session_scoped_tenant_guc_the_no_proxy_rule_rests_on_is_intact() -> None:
    """Read-only, and it asserts the *reason* rather than the conclusion.

    "No RDS Proxy" is only correct while the tenant scope is session-scoped. If
    a future change made it transaction-scoped, the test above would keep
    passing while the argument behind it had gone -- so the argument is pinned
    here, where a change to it fails a deployment test and prompts the question.
    """
    engine = (
        ROOT / "services" / "analytics" / "src" / "ramos" / "db" / "engine.py"
    ).read_text(encoding="utf-8")
    # The statement, not a bracket-blind regex. `set_config\([^)]*\)` stops at
    # the FIRST `)`, so the day an argument becomes a call --
    # `set_config('ramos.tenant_id', str(tenant), false)` -- it would return a
    # truncated fragment and both checks below would silently stop meaning
    # anything. Scanning to the balanced close keeps them honest.
    calls = []
    for match in re.finditer(r"set_config\(", engine):
        depth, i = 0, match.end() - 1
        while i < len(engine):
            if engine[i] == "(":
                depth += 1
            elif engine[i] == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        assert depth == 0, "unbalanced set_config( in db/engine.py"
        calls.append(engine[match.start() : i + 1])

    assert calls, "db/engine.py no longer sets the tenant GUC through set_config"
    for call in calls:
        assert "ramos.tenant_id" in call
        assert re.search(r",\s*false\s*\)\Z", call), (
            f"the tenant scope is no longer session-scoped: {call!r}. Postgres "
            f"discards a transaction-local setting at every commit, and this "
            f"code commits mid-session."
        )


# ================================================= monitoring cannot be absent


def test_alarms_cannot_be_silently_skipped(template: dict) -> None:
    """`AlarmEmail` defaulted to empty, and empty skipped the SNS topic and all
    four alarms through a condition -- so the stack reported CREATE_COMPLETE
    carrying no monitoring at all, indistinguishable in the console from a fully
    alarmed one."""
    param = template["Parameters"]["AlarmEmail"]
    assert "Default" not in param, "AlarmEmail is optional again"
    assert param.get("MinLength", 0) >= 1

    alarms = {
        n: b for n, b in template["Resources"].items()
        if b["Type"] in ("AWS::CloudWatch::Alarm", "AWS::SNS::Topic")
    }
    assert len(alarms) >= 5, f"monitoring resources went missing: {sorted(alarms)}"
    for name, body in alarms.items():
        assert "Condition" not in body, (
            f"{name} is conditional, so a stack can complete without it"
        )
        if body["Type"] == "AWS::CloudWatch::Alarm":
            assert body["Properties"]["AlarmActions"] == [{"Ref": "AlarmTopic"}]


def test_the_unconfirmed_subscription_is_called_out(template: dict) -> None:
    """An SNS email subscription delivers nothing until somebody clicks the
    confirmation, and an unconfirmed one looks configured from every angle
    except `list-subscriptions-by-topic`."""
    output = template["Outputs"]["AlarmTopicArn"]["Description"]
    assert "list-subscriptions-by-topic" in output


# ============ 18, 19. what this deployment work is not allowed to have touched


#: The tag naming the application source this deployment work is approved
#: against. Re-cut at each release: a freeze that is never moved can only ever be
#: true once, and a stale one certifies nothing — `ramos-scenario-reasons-rc1`
#: sat here through two shipped releases, so the test it feeds was comparing
#: against a baseline the deployment had passed months earlier.
#:
#: **Moving it does not create a self-reference, and the reason is the path.**
#: The two tests below diff `services/analytics/src/` only, and this constant
#: lives in `services/analytics/tests/` — outside the frozen path. So the
#: follow-up commit that points it at a new tag touches nothing the freeze
#: covers, the diff it is compared against stays empty, and the test can still
#: describe the source it is testing. That is the established pattern: `6319abe`
#: last set this constant and touched `deploy/`, `docs/` and `tests/` with not
#: one file under `src/`.
#:
#: The rule that keeps it that way: **never move this constant in the same
#: commit as a change under `services/analytics/src/`.** Tag the release commit
#: first, then point this at it.
APPLICATION_FREEZE = "ramos-pre-aws-rc4"


def _git(*args: str) -> str:
    """Run git, or skip. These two tests are the only ones here needing it."""
    import subprocess

    try:
        done = subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        pytest.skip(f"git is not usable here: {exc}")
    if done.returncode != 0:
        pytest.skip(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def _frozen_tag_exists() -> bool:
    import subprocess

    try:
        done = subprocess.run(
            ["git", "rev-parse", "--verify", f"{APPLICATION_FREEZE}^{{commit}}"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover
        return False
    return done.returncode == 0


def test_the_application_source_is_identical_to_the_approved_freeze() -> None:
    """Every AWS pass since has been deployment configuration only.

    This is the assertion the whole sequence of deployment work rests on: the
    application that was reviewed, tested and frozen is the application that
    gets deployed. A test is the right place for it because the claim is made in
    a report every time, and a claim nobody checks is one that eventually stops
    being true -- one convenient edit to a config default, one "while I am in
    here" fix to a log line.

    Skips rather than fails where git cannot answer: a false pass would be
    worse, but so would a red suite on a machine with no git and no way to tell.
    """
    if not _frozen_tag_exists():
        pytest.skip(f"{APPLICATION_FREEZE} is not present in this checkout")

    changed = _git(
        "diff", "--name-only", APPLICATION_FREEZE, "HEAD", "--",
        "services/analytics/src/",
    ).split()
    assert not changed, (
        f"application source has moved since {APPLICATION_FREEZE}, which every "
        f"deployment report since has said it did not:\n  " + "\n  ".join(changed)
    )


def test_the_frozen_fargate_candidate_is_byte_for_byte_unchanged() -> None:
    """A separate, frozen candidate that this EC2/RDS work must not touch.

    It carries two `us-west-2` references of its own. They are REPORTED and left
    alone -- correcting them would be editing a frozen artifact to tidy it,
    which is how a freeze stops meaning anything. `deploy/aws/fargate/` is also
    the one directory the region sweep in this module deliberately skips, so
    without this test nothing would notice it changing at all.
    """
    if not _frozen_tag_exists():
        pytest.skip(f"{APPLICATION_FREEZE} is not present in this checkout")

    changed = _git(
        "diff", "--name-only", APPLICATION_FREEZE, "HEAD", "--", "deploy/aws/fargate/",
    ).split()
    assert not changed, (
        "the frozen Docker/ECS/Fargate candidate has been modified:\n  "
        + "\n  ".join(changed)
    )


# ===================== the change-set contract: exactly these, and nothing else


#: What `aws cloudformation deploy --no-execute-changeset` must propose, to the
#: logical id. Every entry was named in the approved provisioning plan.
EXPECTED_RESOURCES = {
    "DbSubnetA": "AWS::EC2::Subnet",
    "DbSubnetB": "AWS::EC2::Subnet",
    "DbRouteTable": "AWS::EC2::RouteTable",
    "DbRouteAssocA": "AWS::EC2::SubnetRouteTableAssociation",
    "DbRouteAssocB": "AWS::EC2::SubnetRouteTableAssociation",
    "AppSecurityGroup": "AWS::EC2::SecurityGroup",
    "DBSecurityGroup": "AWS::EC2::SecurityGroup",
    "AppToDatabaseEgress": "AWS::EC2::SecurityGroupEgress",
    "EncryptionKey": "AWS::KMS::Key",
    "EncryptionKeyAlias": "AWS::KMS::Alias",
    "InstanceRole": "AWS::IAM::Role",
    "InstanceProfile": "AWS::IAM::InstanceProfile",
    "DBSubnetGroup": "AWS::RDS::DBSubnetGroup",
    "DBParameterGroup": "AWS::RDS::DBParameterGroup",
    "Database": "AWS::RDS::DBInstance",
    "AppInstance": "AWS::EC2::Instance",
    "AlarmTopic": "AWS::SNS::Topic",
    "AlarmInstanceStatus": "AWS::CloudWatch::Alarm",
    "AlarmDiskSpace": "AWS::CloudWatch::Alarm",
    "AlarmDbStorage": "AWS::CloudWatch::Alarm",
    "AlarmDbCpu": "AWS::CloudWatch::Alarm",
    "AppLogGroup": "AWS::Logs::LogGroup",
    # The secondary logical backup. Added when S3 stopped being deferred; the
    # count in this test's name moved with them, deliberately, so that the
    # number an operator compares a change set against is never stale.
    "BackupBucket": "AWS::S3::Bucket",
    "BackupBucketPolicy": "AWS::S3::BucketPolicy",
}


def test_the_change_set_would_propose_exactly_these_24_resources(
    types: dict,
) -> None:
    """The list the operator checks a change set against, as an equality.

    An operator reading a change set is looking for something that should not
    be there, and the hard part of that is knowing what should. This pins the
    answer so the review is a comparison rather than a judgement -- and it is an
    EQUALITY, not a subset: a resource quietly added here would otherwise pass
    every other test in this module and appear in the change set as one more
    line among twenty-two that the operator has no baseline for.
    """
    assert types == EXPECTED_RESOURCES, (
        "the stack no longer matches the approved 24-resource inventory.\n"
        f"  unexpected: {sorted(set(types) - set(EXPECTED_RESOURCES))}\n"
        f"  missing:    {sorted(set(EXPECTED_RESOURCES) - set(types))}\n"
        f"  retyped:    {sorted(k for k in set(types) & set(EXPECTED_RESOURCES) if types[k] != EXPECTED_RESOURCES[k])}"
    )
    assert len(types) == 24


def test_none_of_the_forbidden_resource_kinds_appears(types: dict) -> None:
    """Stated as a prohibition as well as an inventory, deliberately.

    The equality above already refuses all of these -- but it refuses them as
    "not on the list", which is a failure message that says nothing about WHY.
    These are the seven the approval specifically excluded, and each one gets a
    message naming the reason, because that is what somebody re-adding one needs
    to read.
    """
    reasons = {
        "AWS::EC2::VPC": "a second VPC beside the firm's own",
        "AWS::EC2::InternetGateway": "the existing VPC already has one",
        "AWS::EC2::NatGateway": "~10x the cost of the public IPv4 this uses",
        # AWS::S3::Bucket WAS on this list and is not any more -- the
        # secondary logical backup needs one. What replaces the prohibition is
        # `test_the_stack_creates_one_s3_bucket_and_it_is_the_backup_bucket`,
        # an equality on WHICH bucket rather than a ban on buckets.
        "AWS::IAM::User": "the instance profile supplies credentials",
        "AWS::IAM::AccessKey": "a permanent key outlives the instance",
        "AWS::RDS::DBProxy": "transaction pooling silently breaks tenant scope",
    }
    for kind, why in reasons.items():
        offenders = [n for n, t in types.items() if t == kind]
        assert not offenders, f"{offenders} is a {kind}: {why}"

    # DBProxyEndpoint and DBProxyTargetGroup are separate types and would not be
    # caught by an exact-match on DBProxy alone.
    assert not [n for n, t in types.items() if "DBProxy" in t]


def test_the_deploy_command_agrees_with_the_template_and_the_inventory(
    readme: str, template: dict
) -> None:
    """The runbook's parameter values against the template's own defaults.

    Two documents now state the same CIDRs -- `infrastructure.yaml`'s parameter
    defaults and the deploy command in README.md -- and two statements of one
    value is how they come to disagree. The failure would be quiet: the command
    passes an explicit override, so a template default edited and not mirrored
    here changes nothing about what deploys and everything about what the
    template appears to say.

    Also pins the two facts a reader of the command cannot check for themselves:
    that `AppSubnetId` is the us-east-2a subnet from the verified inventory, and
    that the DB availability zones are the other two.
    """
    commands = [
        block
        for block in re.findall(r"```bash\n(.*?)```", readme, re.S)
        if "cloudformation deploy" in block
    ]
    assert len(commands) == 1, (
        f"expected exactly one deploy command in README.md, found {len(commands)}"
    )
    command = commands[0]

    # Line-at-a-time with the shell continuation stripped first, rather than one
    # regex that has to match a trailing backslash. The regex version was
    # written twice and wrong both times -- the escaping collapsed to an
    # optional literal `?`, so it matched nothing and `given` came back empty.
    # A KeyError caught that; a `.get()` would have made it pass on nothing.
    given: dict[str, str] = {}
    for line in command.splitlines():
        line = line.strip().rstrip("\\").strip()
        if "=" in line and not line.startswith("--"):
            key, _, value = line.partition("=")
            if key.isidentifier():
                given[key] = value
    assert given, "no PARAM=value pairs were parsed out of the deploy command"

    for name in ("DbSubnetACidr", "DbSubnetBCidr"):
        assert given[name] == template["Parameters"][name]["Default"], (
            f"README.md passes {name}={given[name]} but the template defaults to "
            f"{template['Parameters'][name]['Default']}"
        )

    assert given["VpcId"] == "vpc-0d832ea4ad3b12a65"
    assert given["AppSubnetId"] == "subnet-0b2ce6af1b888e1e4", (
        "the app subnet is not the verified us-east-2a subnet"
    )
    assert given["InstanceType"] == "t3.medium"

    # EC2 in 2a, both database subnets elsewhere -- deliberate, and the reason
    # the runbook no longer advises matching the app subnet's zone.
    assert given["DbSubnetAAz"] == "us-east-2b"
    assert given["DbSubnetBAz"] == "us-east-2c"
    assert given["DbSubnetAAz"] != given["DbSubnetBAz"], (
        "RDS refuses a DB subnet group whose subnets share one availability zone"
    )

    # The operator supplies this. An address here would be somebody's real
    # inbox, committed, and wrong.
    assert "@" not in given.get("AlarmEmail", ""), (
        f"AlarmEmail carries a literal address ({given.get('AlarmEmail')!r}) "
        f"rather than a placeholder for the operator to fill in"
    )


def test_the_change_set_command_creates_without_executing(readme: str) -> None:
    """`--no-execute-changeset` is the whole safety property of this phase.

    Without it, `cloudformation deploy` creates AND executes in one step -- 22
    resources including a database, from a command that looks identical at a
    glance. A runbook that lost this flag would read exactly the same and do
    something entirely different.
    """
    command = next(
        block
        for block in re.findall(r"```bash\n(.*?)```", readme, re.S)
        if "cloudformation deploy" in block
    )

    # THE ARGUMENT, NOT THE STRING. `"--no-execute-changeset" in command` was
    # the first version and a mutation test walked straight through it: comment
    # the flag out as `#--no-execute-changeset` and the substring is still
    # there, so the assertion passed on a command that would have created AND
    # executed a 22-resource stack. Same defect as asserting `"head-object" not
    # in script` against a comment saying not to use head-object.
    arguments = []
    for line in command.splitlines():
        line = line.split("#", 1)[0].strip().rstrip("\\").strip()
        arguments.extend(line.split())
    assert "--no-execute-changeset" in arguments, (
        "the deploy command would CREATE AND EXECUTE the stack. The flag is "
        f"missing or commented out. Parsed arguments: {arguments}"
    )
    assert "--region" in arguments
    assert arguments[arguments.index("--region") + 1] == REGION
    for secret in (
        "DATABASE_URL", "UW_API_KEY", "RAMOS_SESSION_SECRET",
        "MasterUserPassword", "CF-Access-Client-Secret",
    ):
        assert secret not in command, f"{secret} appears in the deploy command"
