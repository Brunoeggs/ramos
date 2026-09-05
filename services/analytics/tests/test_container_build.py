"""The container and the Fargate stack, asserted over the files themselves.

Docker is not installed on this machine, so none of this builds an image. What
it can do is hold the deployment artifacts to the claims made about them — and
those claims are the security posture, not decoration.

THE ONE THAT MATTERS MOST is the build context. The repository working
directory contains, right now, `.env` with three live production secrets, four
Bloomberg master workbooks and a real client workbook of holdings and market
values. A `COPY . .` under a permissive ignore file puts whichever of those the
patterns missed into a layer, into a registry, permanently. So `.dockerignore`
is deny-by-default and this module proves it stays that way.

Everything here reads files. No Docker, no AWS, no network, no database. ~50 ms.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
ECS = ROOT / "deploy" / "aws" / "fargate" / "ecs.yaml"
HEALTHCHECK = ROOT / "deploy" / "aws" / "fargate" / "healthcheck.py"


def read(path: Path) -> str:
    if not path.is_file():
        pytest.fail(f"{path.relative_to(ROOT)} is missing")
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def stack() -> dict:
    """The Fargate template, intrinsics preserved so references can be checked."""
    yaml = pytest.importorskip("yaml", reason="pyyaml is dev-only")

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
    return yaml.load(read(ECS), Loader=Loader)


def container(stack: dict, name: str) -> dict:
    defs = stack["Resources"]["TaskDefinition"]["Properties"]["ContainerDefinitions"]
    for entry in defs:
        if entry["Name"] == name:
            return entry
    pytest.fail(f"no container named {name!r} in the task definition")


# ==================================================== the build context


def test_the_dockerignore_denies_everything_by_default():
    """A deny-list is a list of the mistakes somebody already thought of.

    This working directory holds `.env` (UW_API_KEY, DATABASE_URL,
    RAMOS_SESSION_SECRET), four Bloomberg masters and a real client workbook.
    The first non-comment line must be `*`.
    """
    lines = [
        line.strip()
        for line in read(DOCKERIGNORE).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines, ".dockerignore has no rules at all"
    assert lines[0] == "*", (
        f"the first rule is {lines[0]!r}, not `*`. A pattern-based ignore file "
        "ships whatever it did not think of, and this repository contains live "
        "production secrets and client data."
    )


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".git",
        "data",
        "venv",
        "node_modules",
        "services/analytics/tests",
        "services/analytics/data",
        "shots",
        "logs",
        ".agents",
    ],
)
def test_nothing_sensitive_is_re_admitted(path: str):
    """`*` denies these; the test is that no `!` rule lets one back in.

    Checked as an absence rather than by simulating Docker's matcher, because
    the allow-list is short and explicit and any `!` naming these would be a
    deliberate act that should fail loudly.
    """
    allowed = [
        line.strip().lstrip("!")
        for line in read(DOCKERIGNORE).splitlines()
        if line.strip().startswith("!")
    ]
    for rule in allowed:
        assert not rule.startswith(path), (
            f".dockerignore re-admits {path!r} via `!{rule}`"
        )


def test_every_parent_directory_is_re_admitted_explicitly():
    """`*` excludes `services`; whether a later `!services/analytics/src`
    re-admits something inside an excluded directory is matcher-dependent.
    BuildKit descends when an exception could match a descendant; the legacy
    builder is less forgiving about pruned parents.

    Rather than depend on which builder runs, each level is re-admitted and
    then narrowed with a following `dir/*`. This asserts that idiom is intact —
    `test_the_context_still_contains_what_the_build_needs` below asserts the
    resulting behaviour.
    """
    rules = [pattern for _, pattern in _rules()]
    for parent in ("services", "services/analytics", "docs", "deploy"):
        assert parent in rules, f"{parent} is never re-admitted"
        assert f"{parent}/*" in rules, (
            f"{parent} is re-admitted wholesale and never narrowed"
        )


def test_the_sensitive_files_this_guards_against_really_are_present():
    """The premise, asserted rather than assumed.

    If these ever stop existing the tests above become vacuous and somebody
    should be told, rather than the suite quietly guarding nothing.
    """
    present = [p for p in (ROOT / ".env", ROOT / "data") if p.exists()]
    if not present:
        pytest.skip("no local secrets or data present; the guard is untestable here")
    assert (ROOT / ".env").exists()


# ========================================================== the Dockerfile


def test_the_image_runs_as_a_non_root_user():
    text = read(DOCKERFILE)
    users = re.findall(r"^USER\s+(\S+)", text, re.MULTILINE)
    assert users, "the Dockerfile never sets USER, so the container runs as root"
    assert users[-1].split(":")[0] not in ("root", "0"), f"final USER is {users[-1]}"
    assert "10001" in users[-1], (
        "the runtime uid is not the fixed 10001 the EFS access point points at"
    )


def test_no_secret_is_baked_into_the_image():
    """No ARG, no ENV, no COPY that could carry a credential."""
    text = _instructions(read(DOCKERFILE))
    for forbidden in (
        "RAMOS_SESSION_SECRET",
        "DATABASE_URL",
        "UW_API_KEY",
        "TUNNEL_TOKEN",
        "AWS_ACCESS_KEY",
        "AWS_SECRET",
    ):
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert forbidden not in stripped, (
                f"{forbidden} appears in a Dockerfile instruction: {stripped[:80]}"
            )
    assert not re.search(r"^ARG\s", text, re.MULTILINE), (
        "build arguments are visible in image history; this image needs none"
    )
    assert "COPY .env" not in text and "COPY ." not in text.replace("COPY ./", "x"), (
        "a blanket COPY would rely on .dockerignore alone"
    )


def _instructions(text: str) -> str:
    """The Dockerfile with comments stripped.

    Asserting on the whole file is the trap this codebase has hit twice before:
    a comment explaining that the image does NOT run migrations reads, to a
    substring check, exactly like an image that does.
    """
    return "\n".join(
        line for line in text.splitlines() if not line.strip().startswith("#")
    )


def test_the_start_command_is_explicit_and_runs_no_migration():
    text = _instructions(read(DOCKERFILE))
    assert "ramos.api.app:app" in text, "the production ASGI entry point is not used"
    for forbidden in ("jobs.migrate", "jobs.bootstrap", "jobs.seed", "alembic"):
        assert forbidden not in text, (
            f"the image runs {forbidden} — migrations and bootstrap are one-off "
            "tasks with a different database role, not web-container startup"
        )


def test_the_start_command_keeps_the_flags_that_carry_security_meaning():
    text = _instructions(read(DOCKERFILE))
    assert "--no-proxy-headers" in text, (
        "without this uvicorn rewrites scope['client'] from X-Forwarded-For, "
        "which cloudflared sets — turning the socket peer into an "
        "attacker-chosen string and deleting the per-source login throttle"
    )
    assert "--no-server-header" in text
    # exec form, so uvicorn is PID 1 and receives SIGTERM directly.
    assert re.search(r'CMD\s*\[', text), (
        "CMD is in shell form, so SIGTERM never reaches uvicorn and every stop "
        "is a timeout followed by SIGKILL"
    )


def test_bytecode_is_compiled_at_build_time():
    """The rootfs is read-only at runtime. CPython does not error on an
    unwritable __pycache__ — it silently recompiles every module on every
    start, forever, and the only symptom is a slow cold start.

    Read from the INSTRUCTIONS, not the file. Every sibling test here strips
    comments first, for the reason this module states twice: a comment
    explaining a step reads, to a substring check, exactly like the step. This
    one had been left reading raw text, so a deleted `RUN` with a surviving
    paraphrase would have passed it.
    """
    assert "compileall" in _instructions(read(DOCKERFILE))


def test_the_repository_shape_is_preserved():
    """`REPO_ROOT = Path(__file__).resolve().parents[4]`. The tree must be laid
    out as /app/services/analytics/src/ramos/ with /app/docs beside it."""
    text = _instructions(read(DOCKERFILE))
    assert "/app/services/analytics/src" in text
    assert "/app/docs" in text
    assert "-e services/analytics" in text or "-e /app/services/analytics" in text, (
        "a non-editable install puts the package in site-packages and REPO_ROOT "
        "then points somewhere arbitrary inside the interpreter tree"
    )
    assert "--no-deps" in text, (
        "the pinned lock is the install contract; resolving the extras afresh "
        "is a different dependency set"
    )


# ============================================================ the ECS task


def test_the_task_security_group_has_no_inbound_rule(stack: dict):
    props = stack["Resources"]["TaskSecurityGroup"]["Properties"]
    assert "SecurityGroupIngress" not in props, (
        "the task security group has an inbound rule. Ingress is Cloudflare "
        "Tunnel, dialled outbound by the sidecar; nothing connects in."
    )


def test_there_is_no_load_balancer_and_no_public_route(stack: dict):
    """The security invariant: no alternate path that bypasses Cloudflare Access."""
    text = json.dumps(stack)
    for forbidden in (
        "AWS::ElasticLoadBalancingV2",
        "TargetGroup",
        "Listener",
        "AWS::ServiceDiscovery",
    ):
        assert forbidden not in text, f"{forbidden} creates a second route in"
    service = stack["Resources"]["Service"]["Properties"]
    assert "LoadBalancers" not in service
    assert "ServiceRegistries" not in service


def test_the_task_can_reach_the_database(stack: dict):
    """The RC2 defect, in its Fargate form. Egress must include 5432 or the
    task cannot open a connection at all — stateful groups still require the
    initiating direction to be permitted by the source."""
    rule = stack["Resources"]["TaskToDatabaseEgress"]["Properties"]
    assert rule["FromPort"] == rule["ToPort"] == 5432
    assert "DestinationSecurityGroupId" in rule
    assert "CidrIp" not in rule


def test_the_security_groups_do_not_reference_each_other(stack: dict):
    """App->DB and DB->App at once is a circular dependency; CloudFormation
    refuses the whole stack and creates nothing. Both directions are standalone
    rules here for exactly that reason."""
    task = json.dumps(stack["Resources"]["TaskSecurityGroup"])
    assert "DatabaseSecurityGroupId" not in task


def test_dns_egress_is_present(stack: dict):
    """Specifying egress at all replaces the default allow-all, and the VPC
    resolver is an ordinary flow subject to it."""
    egress = stack["Resources"]["TaskSecurityGroup"]["Properties"]["SecurityGroupEgress"]
    ports = {(r["IpProtocol"], r["FromPort"]) for r in egress}
    assert ("udp", 53) in ports, "no DNS egress: the task resolves nothing"
    assert ("tcp", 53) in ports


def test_the_ramos_container_is_hardened(stack: dict):
    ramos = container(stack, "ramos")
    # Conditional, because ECS Exec cannot run on a read-only root filesystem.
    # The DEFAULT branch is what ships: Exec off, root filesystem read-only.
    # See test_exec_and_a_read_only_root_cannot_both_be_switched_on.
    assert ramos["ReadonlyRootFilesystem"] == {"Fn::If": ["HasExec", False, True]}
    assert ramos["User"].startswith("10001")
    assert ramos["LinuxParameters"]["Capabilities"]["Drop"] == ["ALL"]
    assert ramos["StopTimeout"] >= 60, (
        "ECS defaults to 30s and a batch export runs tens of seconds; a short "
        "stop timeout SIGKILLs one mid-flight on every deploy"
    )


def test_secrets_are_injected_and_never_duplicated_as_plaintext(stack: dict):
    """ECS resolves `secrets` after `environment`, so a name in both silently
    takes the plaintext value — and shows it in the console."""
    ramos = container(stack, "ramos")
    secret_names = {s["Name"] for s in ramos["Secrets"]}
    env_names = {e["Name"] for e in ramos["Environment"]}
    assert {"RAMOS_SESSION_SECRET", "DATABASE_URL", "UW_API_KEY"} <= secret_names
    overlap = secret_names & env_names
    assert not overlap, f"declared as both plaintext and secret: {sorted(overlap)}"


def test_no_secret_value_appears_anywhere_in_the_template(stack: dict):
    """Only ARNs, and those arrive as parameters."""
    text = json.dumps(stack)
    for shape in ("postgresql://", "ramos_sk_", "-----BEGIN", "AKIA"):
        assert shape not in text, f"something secret-shaped is in the template: {shape}"


def test_the_session_secret_is_shared_and_not_generated(stack: dict):
    ramos = container(stack, "ramos")
    entry = [s for s in ramos["Secrets"] if s["Name"] == "RAMOS_SESSION_SECRET"]
    assert entry, "RAMOS_SESSION_SECRET is not injected"
    assert "SessionSecretArn" in json.dumps(entry[0]["ValueFrom"]), (
        "the session secret does not come from the shared parameter; a "
        "per-task value makes CSRF fail intermittently across tasks"
    )


def test_the_health_check_does_not_weaken_host_validation(stack: dict):
    """`/api/health` returns 421 to `Host: localhost` — the host check runs
    before routing. The fix is a probe that sends an allowed Host, not a wider
    allow-list."""
    ramos = container(stack, "ramos")
    command = " ".join(ramos["HealthCheck"]["Command"])
    assert "healthcheck.py" in command, f"health check is {command!r}"
    assert "localhost" not in command

    allowed = json.dumps(
        [e for e in ramos["Environment"] if e["Name"] == "RAMOS_ALLOWED_HOSTS"]
    )
    assert "*" not in allowed, "the host allow-list was widened to a wildcard"

    probe = read(HEALTHCHECK)
    assert "RAMOS_ALLOWED_HOSTS" in probe, (
        "the probe hardcodes a host instead of deriving it from the allow-list, "
        "so the two can drift and the check can pass while traffic is refused"
    )


def test_the_sidecar_reaches_ramos_over_loopback_and_holds_no_baked_credential(stack: dict):
    tunnel = container(stack, "cloudflared")
    assert tunnel["ReadonlyRootFilesystem"] is True
    secret_names = {s["Name"] for s in tunnel["Secrets"]}
    assert "TUNNEL_TOKEN" in secret_names
    command = json.dumps(tunnel.get("Command", []))
    assert "TUNNEL_TOKEN" not in command and "--token" not in command, (
        "the tunnel token is on the command line, where `ps` and the ECS "
        "console both show it"
    )


def test_the_task_uses_awsvpc(stack: dict):
    """The documented basis for loopback between containers: AWS states that in
    awsvpc mode the containers share the pause container's network stack and
    "can communicate with each other over the localhost interface"."""
    assert stack["Resources"]["TaskDefinition"]["Properties"]["NetworkMode"] == "awsvpc"


def test_execution_and_task_roles_are_separate_and_narrow(stack: dict):
    """The execution role pulls the image and reads secrets before the
    container starts. The task role is the running application, which calls no
    AWS API — collapsing them would let application code read its own secrets."""
    resources = stack["Resources"]
    assert "ExecutionRole" in resources and "TaskRole" in resources

    task_policy = json.dumps(resources["TaskRole"]["Properties"]["Policies"])
    for forbidden in ("ssm:GetParameter", "secretsmanager:", "ecr:", "s3:"):
        assert forbidden not in task_policy, (
            f"the task role grants {forbidden}; the application needs none of it"
        )

    execution_policy = json.dumps(resources["ExecutionRole"]["Properties"]["Policies"])
    assert '"Resource": "*"' not in execution_policy.replace(" ", ""), (
        "the execution role reads secrets by wildcard rather than by named ARN"
    )


def test_efs_is_optional_and_off_by_default(stack: dict):
    """Option C needs no persistent storage. EFS exists only for A'."""
    assert stack["Parameters"]["EnableEfs"]["Default"] == "false"
    for name in ("FileSystem", "AccessPoint", "EfsSecurityGroup", "MountTargetA"):
        assert stack["Resources"][name].get("Condition") == "HasEfs", (
            f"{name} is created unconditionally; Option C does not need it"
        )


def test_efs_when_enabled_is_encrypted_and_least_privilege(stack: dict):
    fs = stack["Resources"]["FileSystem"]["Properties"]
    assert fs["Encrypted"] is True
    point = stack["Resources"]["AccessPoint"]["Properties"]
    assert point["PosixUser"]["Uid"] == 10001, "uid does not match the image's user"
    assert point["RootDirectory"]["CreationInfo"]["Permissions"] == "0700", (
        "the 0700 mode is the per-workspace workbook boundary that row-level "
        "security has no jurisdiction over"
    )
    ingress = stack["Resources"]["EfsSecurityGroup"]["Properties"]["SecurityGroupIngress"]
    assert len(ingress) == 1 and "SourceSecurityGroupId" in ingress[0]


def test_the_registry_is_immutable_and_scanned(stack: dict):
    repo = stack["Resources"]["Repository"]["Properties"]
    assert repo["ImageTagMutability"] == "IMMUTABLE", (
        "a movable tag makes the record of what is running a claim rather than "
        "a fact"
    )
    assert repo["ImageScanningConfiguration"]["ScanOnPush"] is True
    assert repo["EncryptionConfiguration"]["EncryptionType"] == "KMS"


def test_the_service_deploys_by_digest_not_by_a_moving_tag(stack: dict):
    ramos = container(stack, "ramos")
    image = json.dumps(ramos["Image"])
    assert "ImageDigest" in image, "the image is not pinned by digest"
    assert ":latest" not in image


def test_a_crash_loop_is_stopped_rather_than_repeated_forever(stack: dict):
    """systemd's StartLimitBurst=5 had no ECS equivalent; the circuit breaker
    is what replaces it."""
    service = stack["Resources"]["Service"]["Properties"]
    breaker = service["DeploymentConfiguration"]["DeploymentCircuitBreaker"]
    assert breaker["Enable"] is True
    assert breaker["Rollback"] is True


def test_ecs_exec_is_audited(stack: dict):
    """It replaces SSM Session Manager as the administrative path — and its
    audit trail, but only if the logging is configured."""
    cluster = stack["Resources"]["Cluster"]["Properties"]
    exec_config = cluster["Configuration"]["ExecuteCommandConfiguration"]
    assert exec_config["Logging"] == "OVERRIDE"
    assert exec_config["LogConfiguration"]["CloudWatchEncryptionEnabled"] is True


def test_no_transaction_pooling_proxy_is_introduced(stack: dict):
    """A transaction-pooling proxy hands one backend to a different client
    between transactions with `ramos.tenant_id` still set from the previous
    borrower — cross-tenant disclosure, enforced faithfully, with no error."""
    text = json.dumps(stack)
    for forbidden in ("DBProxy", "RDSProxy", "pgbouncer", "AWS::RDS::DBProxy"):
        assert forbidden not in text, f"{forbidden} breaks tenant isolation"


def test_the_stack_creates_no_database(stack: dict):
    """RDS belongs to the base stack. This one adds an ingress rule to its
    security group and nothing else."""
    types = {r["Type"] for r in stack["Resources"].values()}
    assert "AWS::RDS::DBInstance" not in types
    assert "AWS::EC2::VPC" not in types
    assert "AWS::EC2::Subnet" not in types


# ============================ the ignore file, actually simulated


def _rules() -> list[tuple[bool, str]]:
    out: list[tuple[bool, str]] = []
    for line in read(DOCKERIGNORE).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        negated = stripped.startswith("!")
        out.append((negated, stripped[1:] if negated else stripped))
    return out


def _is_excluded(relative: str) -> bool:
    """Docker's matcher, closely enough to answer the only question that matters.

    Last matching rule wins, and a rule matching any parent of a path matches
    the path. This is an approximation of Go's `filepath.Match` via `fnmatch`,
    and it is here because the alternative was asserting that a `*` followed by
    a nested `!` re-admits the nested path -- which is matcher-dependent, and
    which this repository has no Docker installed to settle empirically.
    """
    import fnmatch
    from pathlib import PurePosixPath

    parts = relative.split("/")
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    verdict = False
    for negated, pattern in _rules():
        hit = any(fnmatch.fnmatch(p, pattern) for p in prefixes)
        if not hit and pattern.startswith("**/"):
            tail = pattern[3:]
            hit = any(
                fnmatch.fnmatch(p, tail) or fnmatch.fnmatch(PurePosixPath(p).name, tail)
                for p in prefixes
            )
        if hit:
            verdict = not negated
    return verdict


@pytest.mark.parametrize(
    "relative",
    [
        ".env",
        "Ramos_Active_Models_2026-08-25_170115.xlsx",
        "data/master_bloomberg_enrichment.c294b2b7.xlsx",
        "services/analytics/data/master_bloomberg_enrichment.c294b2b7.xlsx",
        ".git/config",
        "venv/Scripts/python.exe",
        "node_modules/x/index.js",
        "shots/home.png",
        ".agents/skill.md",
        "services/analytics/tests/test_api.py",
        "services/analytics/src/ramos/__pycache__/config.pyc",
    ],
)
def test_the_context_excludes_every_secret_and_every_client_file(relative: str):
    """Simulated against the real ignore file, not asserted about it.

    Each of these exists in this working directory today. `.env` holds three
    live production secrets; two of the paths are Bloomberg masters; one is a
    client workbook of holdings and market values.
    """
    assert _is_excluded(relative), f"{relative} would enter the build context"


@pytest.mark.parametrize(
    "relative",
    [
        "services/analytics/src/ramos/config.py",
        "services/analytics/src/ramos/api/static/css/base.css",
        "services/analytics/pyproject.toml",
        "requirements-production.txt",
        "docs/architecture.html",
        "docs/uw-api-findings.md",
        "deploy/aws/fargate/healthcheck.py",
    ],
)
def test_the_context_still_contains_what_the_build_needs(relative: str):
    """The other direction. An over-tight context fails the build loudly, which
    is the safe direction -- but it still fails, and this catches it here."""
    assert not _is_excluded(relative), (
        f"{relative} is excluded; the image cannot be built without it"
    )


# ==================== regressions for the security review


def test_every_container_in_the_task_is_pinned_by_digest(stack: dict):
    """REGRESSION, and the earlier test was the vacuous half of it.

    `test_the_service_deploys_by_digest_not_by_a_moving_tag` inspected only the
    `ramos` container, so `cloudflared:latest` sat beside it undetected — on the
    container that terminates the ENTIRE inbound path and is the only route into
    the task. A redeploy, a scale-out, or a circuit-breaker replacement would
    re-pull whatever `latest` pointed at that moment, with no CloudFormation
    change and no record of what shipped.

    Every container, now, by iteration rather than by name.
    """
    containers = stack["Resources"]["TaskDefinition"]["Properties"][
        "ContainerDefinitions"
    ]
    assert len(containers) >= 2, "the sidecar is gone"
    for entry in containers:
        image = json.dumps(entry["Image"])
        assert ":latest" not in image, f"{entry['Name']} deploys by a moving tag"
        assert "Digest" in image or "Image" in image, (
            f"{entry['Name']}'s image is a literal rather than a pinned parameter: "
            f"{image}"
        )


def test_the_sidecar_image_parameter_refuses_a_tag(stack: dict):
    """Enforced by the template rather than by review.

    An `AllowedPattern` means the stack refuses a tag at deploy time, so this
    cannot regress by somebody editing a default back.
    """
    parameter = stack["Parameters"]["CloudflaredImage"]
    pattern = parameter["AllowedPattern"]
    assert "sha256" in pattern, f"the pattern permits a tag: {pattern}"

    import re

    matcher = re.compile(pattern)
    assert matcher.match("cloudflare/cloudflared@sha256:" + "a" * 64)
    assert matcher.match(""), "an empty value must stay allowed, for a first deploy"
    assert not matcher.match("cloudflare/cloudflared:latest")
    assert not matcher.match("cloudflare/cloudflared:2026.1.0")


def test_the_task_cannot_exist_with_only_one_image_pinned(stack: dict):
    """A task naming one pinned image and one unpinned one is not a
    reproducible deployment, so the condition requires both."""
    condition = json.dumps(stack["Conditions"]["HasImage"])
    assert "ImageDigest" in condition
    assert "CloudflaredImage" in condition
    assert "Fn::And" in condition


def test_the_rds_ca_bundle_is_baked_into_the_image():
    """REGRESSION. The template *claimed* this and nothing delivered it.

    `DATABASE_URL` carries `sslrootcert=/etc/ramos/rds-ca.pem`. RDS server
    certificates chain to Amazon's own RDS PKI — published at
    truststore.pki.rds.amazonaws.com — and NOT to a publicly trusted root, so
    Debian's `ca-certificates` cannot verify them and dropping `sslrootcert`
    fails every connection. On EC2 `bootstrap.sh` fetches it at first boot; a
    Fargate task has no host-provisioning step, so it is baked at build.

    Fails closed, which is the right direction and reads to an operator as
    "the database is down" — which is why it needed catching here.
    """
    text = _instructions(read(DOCKERFILE))
    assert "truststore.pki.rds.amazonaws.com" in text, (
        "the image does not obtain the Amazon RDS CA bundle"
    )
    assert "/etc/ramos/rds-ca.pem" in text, (
        "the bundle is not placed at the path DATABASE_URL's sslrootcert names"
    )
    assert "BEGIN CERTIFICATE" in text, (
        "the download is not verified to be a PEM; an error page served with a "
        "200 would be written as a trust bundle"
    )


def test_the_ca_bundle_is_not_writable_by_the_runtime_user():
    """A writable trust store is a trust store an attacker repoints."""
    text = _instructions(read(DOCKERFILE))
    line = [ln for ln in text.splitlines() if "rds-ca.pem" in ln and "COPY" in ln]
    assert line, "the bundle is never copied into the runtime stage"
    assert "--chown=root:root" in line[0], f"owned by the runtime user: {line[0]}"


def test_the_database_url_parameter_names_the_baked_path(stack: dict):
    """The template and the image must agree on where the bundle is, or the
    operator stores a URL pointing at a path that does not exist."""
    description = stack["Parameters"]["DatabaseUrlArn"]["Description"]
    assert "/etc/ramos/rds-ca.pem" in description
    assert "verify-full" in description


def test_hsts_follows_the_projects_own_staged_rollout(stack: dict):
    """`production.env.example` starts at 86400 with both extensions off, and
    raises only after HTTPS is confirmed stable on the final domain.

    A year with includeSubDomains from the first deploy is a year-long
    commitment made before anyone has confirmed anything — and it is not
    revocable by turning the header off, because browsers have cached it.
    """
    ramos = container(stack, "ramos")
    env = {e["Name"]: e["Value"] for e in ramos["Environment"]}
    assert env["RAMOS_HSTS_MAX_AGE"] == "86400", (
        f"HSTS max-age is {env['RAMOS_HSTS_MAX_AGE']}, not the staged starting "
        "value production.env.example documents"
    )
    assert env["RAMOS_HSTS_INCLUDE_SUBDOMAINS"] == "0"
    assert env.get("RAMOS_HSTS_PRELOAD", "0") == "0", (
        "preload is effectively irreversible; it is not a first-deploy setting"
    )


def test_the_task_architecture_is_a_parameter_not_a_literal(stack: dict):
    """The Dockerfile builds for whatever the builder is.

    An image built on an Apple Silicon laptop is arm64; running it on an X86_64
    task fails at start with an exec format error, which reads as a broken image
    rather than a mismatched setting. Making it a parameter is what lets the two
    halves be set together.
    """
    platform = stack["Resources"]["TaskDefinition"]["Properties"]["RuntimePlatform"]
    assert "Ref" in json.dumps(platform["CpuArchitecture"]), (
        "the architecture is hardcoded and can silently disagree with the image"
    )
    allowed = stack["Parameters"]["CpuArchitecture"]["AllowedValues"]
    assert set(allowed) == {"X86_64", "ARM64"}


def test_the_efs_availability_zone_limit_is_enforced_not_merely_documented(stack: dict):
    """EFS mount targets are per-AZ, and this template creates exactly one.

    A task placed in a subnet with no mount target does not degrade — it fails
    to start. So with EFS on, the SERVICE is pinned to the subnet that has the
    mount target. A comment telling the operator to pass one subnet is advice
    they can ignore; this is a placement the scheduler cannot violate.

    Without EFS the full subnet list is used and the service spreads normally,
    which is the whole reason this is conditional rather than a hardcoded one.
    """
    network = stack["Resources"]["Service"]["Properties"]["NetworkConfiguration"]
    subnets = network["AwsvpcConfiguration"]["Subnets"]

    assert isinstance(subnets, dict) and "Fn::If" in subnets, (
        "the service takes the whole subnet list unconditionally; with EnableEfs "
        "true a task can be placed where no mount target exists and never start"
    )
    condition, when_efs, without_efs = subnets["Fn::If"]
    assert condition == "HasEfs"
    assert when_efs == [{"Fn::Select": [0, {"Ref": "TaskSubnetIds"}]}], (
        "with EFS enabled the service must be pinned to the one subnet "
        "MountTargetA is created in"
    )
    assert without_efs == {"Ref": "TaskSubnetIds"}, (
        "without EFS the service should still spread across every subnet given"
    )

    mount_target = stack["Resources"]["MountTargetA"]["Properties"]
    assert mount_target["SubnetId"] == {"Fn::Select": [0, {"Ref": "TaskSubnetIds"}]}, (
        "the mount target and the pinned service subnet have drifted apart"
    )


def test_the_ca_download_does_not_depend_on_a_buildkit_only_feature():
    """Dockerfile heredocs (`RUN <<'PY'`) need BuildKit frontend 1.4+ and fail
    outright on the classic builder, which some CI still uses.

    A candidate image somebody else's pipeline cannot build is not a candidate.
    """
    text = _instructions(read(DOCKERFILE))
    assert "<<" not in text, (
        "the Dockerfile uses a heredoc; it will not build under DOCKER_BUILDKIT=0"
    )


def test_the_embedded_ca_fetch_is_valid_python():
    """It is a one-liner inside a shell string inside a Dockerfile. Three levels
    of quoting, and a syntax error there fails the build with a message about
    none of them."""
    text = read(DOCKERFILE)
    found = re.search(r'RUN python -c "(.*?)"\n', text, re.S)
    assert found, "the CA fetch is not in the expected form"
    compile(found.group(1).replace("\\n", ""), "<rds-ca>", "exec")


# ===========================================================================
# ECS Exec, the read-only root filesystem, and the writable paths.
#
# Every test below is a regression for a finding from the correctness review.
# ===========================================================================


def test_exec_and_a_read_only_root_cannot_both_be_switched_on(stack: dict):
    """AWS does not support the combination, and it fails at session time.

    From the ECS Exec considerations, verbatim: "The SSM agent requires that
    the container file system can be written to in order to create the required
    directories and files. Therefore, making the root file system read-only
    using the readonlyRootFilesystem task definition parameter, or any other
    method, isn't supported."

    The trap is that the unsupported pair is the one that LOOKS most careful —
    read-only root plus break-glass access — and nothing refuses it at deploy
    time. It deploys green and the shell fails during the incident it was
    turned on for. So the two are one parameter driving both fields, and there
    is no way to express the broken combination.
    """
    ramos = container(stack, "ramos")
    service = stack["Resources"]["Service"]["Properties"]

    assert service["EnableExecuteCommand"] == {"Ref": "EnableExecuteCommand"}, (
        "Exec is hardcoded on the service; it must follow the same parameter "
        "that relaxes the root filesystem, or the two can contradict each other"
    )
    assert ramos["ReadonlyRootFilesystem"] == {"Fn::If": ["HasExec", False, True]}

    condition = stack["Conditions"]["HasExec"]
    assert condition == {"Fn::Equals": [{"Ref": "EnableExecuteCommand"}, "true"]}


def test_break_glass_access_is_off_by_default(stack: dict):
    """The steady state keeps the read-only root filesystem.

    None of the one-off procedures needs Exec: migrations, bootstrap and owner
    recovery are run-task with a command override and their own database role.
    """
    parameter = stack["Parameters"]["EnableExecuteCommand"]
    assert parameter["Default"] == "false"
    assert set(parameter["AllowedValues"]) == {"true", "false"}


def test_the_task_role_can_actually_use_exec(stack: dict):
    """Two permissions AWS's own documented policy carries and this one lacked.

    The cluster encrypts Exec sessions with the customer-managed key, so the
    TASK role needs kms:Decrypt — the container is what decrypts the session.
    The execution role's kms:Decrypt is a different grant for reading secrets
    and does not cover it. Without either permission Exec fails to open a
    session while every other part of the task reports healthy, which is the
    silent-failure shape: a break-glass path that is broken until used.
    """
    policies = json.dumps(stack["Resources"]["TaskRole"]["Properties"]["Policies"])
    assert "kms:Decrypt" in policies, (
        "the cluster sets a KMS key for Exec but the task role cannot decrypt "
        "the session"
    )
    assert "logs:DescribeLogStreams" in policies, (
        "Exec session logging needs DescribeLogStreams; without it the audit "
        "trail this feature is enabled for does not get written"
    )


def test_exec_session_encryption_uses_the_customer_managed_key(stack: dict):
    exec_config = (
        stack["Resources"]["Cluster"]["Properties"]
        ["Configuration"]["ExecuteCommandConfiguration"]
    )
    assert exec_config["KmsKeyId"] == {"Ref": "EncryptionKeyArn"}


def test_the_writable_paths_exist_even_with_a_read_only_root(stack: dict):
    """A read-only root filesystem is only survivable if what writes has a
    volume. Two things do.

    /tmp — starlette's multipart parser spools an upload to a real temp file
    above spool_max_size (1 MiB); the A' workbook upload accepts up to 8 MiB.

    RAMOS_DATA_DIR — `workbook.save()` calls mkdir OUTSIDE the try block that
    converts an OSError to WorkbookLocked, so an unwritable path raises a bare
    OSError. The template used to claim that degraded gracefully. It does not,
    so the path is writable instead.
    """
    ramos = container(stack, "ramos")
    mounts = {m["ContainerPath"]: m for m in ramos["MountPoints"]}

    data_dir = next(
        e["Value"] for e in ramos["Environment"] if e["Name"] == "RAMOS_DATA_DIR"
    )
    for path in ("/tmp", data_dir):
        assert path in mounts, f"{path} is not mounted and the root is read-only"
        assert mounts[path]["ReadOnly"] is False, f"{path} is mounted read-only"

    # Unconditional: whether the data survives the task is EnableEfs's business,
    # whether it can be written at all is not.
    assert not isinstance(ramos["MountPoints"], dict), (
        "the mounts are conditional; with EnableEfs false the application would "
        "have no writable data directory at all"
    )


def test_the_data_volume_is_ephemeral_without_efs_and_efs_backed_with_it(stack: dict):
    volumes = stack["Resources"]["TaskDefinition"]["Properties"]["Volumes"]
    assert "Fn::If" in volumes
    condition, with_efs, without_efs = volumes["Fn::If"]
    assert condition == "HasEfs"

    by_name = {v["Name"]: v for v in without_efs}
    assert set(by_name) == {"ramos-tmp", "ramos-data"}
    for volume in without_efs:
        assert set(volume) == {"Name"}, (
            f"{volume['Name']} carries a configuration; a bare name is what "
            "makes it ephemeral task storage"
        )

    efs_by_name = {v["Name"]: v for v in with_efs}
    assert set(efs_by_name) == {"ramos-tmp", "ramos-data"}
    assert "EFSVolumeConfiguration" in efs_by_name["ramos-data"]
    assert set(efs_by_name["ramos-tmp"]) == {"Name"}, (
        "/tmp must stay ephemeral; spooled uploads on a shared filesystem are "
        "one task's scratch visible to another"
    )


def test_the_image_owns_its_data_directory(stack: dict):
    """A volume whose container path does not exist in the image is created
    root-owned, and the container runs as 10001. Creating it in the image first
    is what gives the mount an owner to inherit — so the chown is not tidiness,
    it is the difference between a writable data directory and a mounted volume
    the application cannot write to."""
    instructions = _instructions(read(DOCKERFILE))
    data_dir = next(
        e["Value"]
        for e in container(stack, "ramos")["Environment"]
        if e["Name"] == "RAMOS_DATA_DIR"
    )
    assert f"mkdir -p {data_dir}" in instructions, (
        f"{data_dir} is mounted by the task definition but never created in "
        "the image"
    )
    chown = re.search(r"chown\s+10001:10001[^\n]*", instructions)
    assert chown and data_dir in chown.group(0), (
        "the data directory is created but not owned by the runtime uid"
    )


def test_the_deployed_signal_path_is_described_accurately(stack: dict):
    """`initProcessEnabled` means ECS's init is PID 1, not uvicorn.

    The claim that mattered — exec form, so SIGTERM is not swallowed by a
    shell — is true either way. The claim that uvicorn is PID 1 is true only
    of a bare `docker run`, and the deployed case is the one an operator
    reasons about during a rolling deploy.
    """
    ramos = container(stack, "ramos")
    assert ramos["LinuxParameters"]["InitProcessEnabled"] is True

    text = read(DOCKERFILE)
    assert "uvicorn is PID 1 and receives SIGTERM directly" not in text, (
        "the Dockerfile still claims uvicorn is PID 1, which is false under "
        "initProcessEnabled"
    )
