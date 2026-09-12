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


def test_the_disk_alarm_watches_a_metric_that_is_published(template: dict) -> None:
    """An alarm with no Dimensions binds to the zero-dimension signature of the
    metric name, which the agent never publishes. With TreatMissingData:
    breaching -- chosen deliberately -- it fires on the first evaluation and
    never clears. A daily false alarm is one nobody reads on the day it is real.
    """
    alarm = template["Resources"]["AlarmDiskSpace"]["Properties"]
    assert "Dimensions" in alarm, "the disk alarm would sit permanently in ALARM"
    names = {d["Name"] for d in alarm["Dimensions"]}
    assert "InstanceId" in names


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
    streams = config["logs"]["logs_collected"]["files"]["collect_list"]
    assert {e["file_path"] for e in streams} == {
        "/var/log/syslog",
        "/var/log/amazon/ssm/amazon-ssm-agent.log",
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
