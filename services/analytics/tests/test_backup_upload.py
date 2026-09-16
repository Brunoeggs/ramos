"""The backup upload: SSE-KMS, the key it names, and the permissions behind it.

THE DEFECT THIS PINS. The first real production backup dumped, verified its
witness rows, and then died on the upload:

    An error occurred (AccessDenied) when calling the CreateMultipartUpload
    operation: ... is not authorized to perform s3:PutObject ... with an
    explicit deny in a resource-based policy.

`aws s3 cp --sse aws:kms` with no key id does NOT inherit the bucket's default
CMK. Bucket default encryption applies to a request that asks for nothing; a
request that explicitly names the algorithm and no key is resolved by S3 to the
AWS-managed `aws/s3` key. So the `s3:x-amz-server-side-encryption-aws-kms-key-id`
condition key IS present on that request, `StringNotEqualsIfExists` does not
exempt it, it does not equal this stack's CMK, and DenyWrongEncryptionKey fires.

The bucket policy was right. The caller was wrong, and the comment beside the
policy asserted the opposite -- which is why these tests read the COMMAND LINES
that run rather than the prose around them.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "deploy" / "aws" / "backup-logical.sh"
TEMPLATE = ROOT / "deploy" / "aws" / "infrastructure.yaml"
BASH = shutil.which("bash")

needs_bash = pytest.mark.skipif(BASH is None, reason="no bash on this machine")

#: The live production key. It must appear nowhere in the repository: the ARN
#: embeds the account id, and the script has to run in any account.
PRODUCTION_ARN = (
    "arn:aws:kms:us-east-2:135188036944:key/bde9ab7d-8ee1-4fef-b3bb-d603f91e39b3"
)
PRODUCTION_ACCOUNT = "135188036944"


def _command_lines() -> list[str]:
    """The script's executable lines, with comments and continuations folded.

    The repo's standing rule for this family of tests: assert on what RUNS. A
    substring search over the whole file would pass on a comment recommending
    the flag, and this script now contains several paragraphs of comment about
    exactly these flags.
    """
    text = SCRIPT.read_text(encoding="utf-8")
    folded = text.replace("\\\n", " ")
    out = []
    for raw in folded.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.append(" ".join(line.split()))
    return out


def _upload_command() -> str:
    hits = [ln for ln in _command_lines() if ln.startswith("aws s3 cp ")]
    assert len(hits) == 1, f"expected exactly one `aws s3 cp`, got {hits}"
    return hits[0]


# ============================================================ the upload itself


def test_the_upload_names_the_kms_key() -> None:
    """THE FIX. Both flags, on the line that runs."""
    cmd = _upload_command()
    assert "--sse aws:kms" in cmd, cmd
    assert "--sse-kms-key-id" in cmd, (
        "the upload does not name a key -- S3 will resolve `--sse aws:kms` to "
        "the AWS-managed aws/s3 key and DenyWrongEncryptionKey will refuse it"
    )


def test_the_key_id_comes_from_configuration_and_is_not_hardcoded() -> None:
    """The ARN embeds an account id, so a literal here is not portable.

    It is also how a second deployment silently writes its backups under
    another account's key, or fails in a way that looks like a bucket problem.
    """
    cmd = _upload_command()
    assert '--sse-kms-key-id "$KMS_KEY_ID"' in cmd, cmd
    assert "arn:aws:kms:" not in cmd, f"the key ARN is hardcoded: {cmd}"


def test_the_production_key_arn_appears_nowhere_in_the_repository() -> None:
    """Not in the script, not in the template, not in the docs.

    Checked across the deployment tree rather than in one file, because the
    convenient place to paste it is whichever file somebody has open.
    """
    offenders = []
    for path in (ROOT / "deploy").rglob("*"):
        if not path.is_file() or path.suffix in (".png", ".xlsx", ".gz"):
            continue
        try:
            body = path.read_text(encoding="utf-8", errors="strict")
        except (UnicodeDecodeError, OSError):
            continue
        if PRODUCTION_ARN in body or PRODUCTION_ACCOUNT in body:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"the production key/account is committed in: {offenders}"


def test_the_key_id_is_read_from_the_documented_environment_variable() -> None:
    lines = _command_lines()
    assert any('KMS_KEY_ID="${RAMOS_BACKUP_KMS_KEY_ID:-}"' in ln for ln in lines), (
        "KMS_KEY_ID is not sourced from RAMOS_BACKUP_KMS_KEY_ID"
    )


def test_a_missing_key_id_is_refused_rather_than_defaulted() -> None:
    """FAIL CLOSED. The refusal must be a refusal, not a fallback.

    Omitting the flag when the variable is unset would silently reproduce the
    exact production failure, on a script that looked like it had been fixed.
    """
    lines = _command_lines()
    assert any(
        '[ -n "$KMS_KEY_ID" ]' in ln and "die" in ln for ln in lines
    ), "there is no refusal when RAMOS_BACKUP_KMS_KEY_ID is unset"


@needs_bash
def test_the_script_actually_exits_nonzero_without_the_key_id() -> None:
    """Executed, not read. The guard above could be present and unreachable.

    URL and BUCKET are supplied so the run reaches the KMS check; nothing here
    touches a database or AWS, because the refusal happens before any of that.
    """
    env = dict(os.environ)
    env.update({
        "RAMOS_BACKUP_URL": "postgresql://ramos_backup:x@127.0.0.1:1/ramos",
        "RAMOS_BACKUP_BUCKET": "example-bucket",
    })
    env.pop("RAMOS_BACKUP_KMS_KEY_ID", None)

    r = subprocess.run(
        [BASH, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=120,
    )
    assert r.returncode != 0, "the script ran on with no KMS key configured"
    assert "RAMOS_BACKUP_KMS_KEY_ID" in r.stderr, r.stderr[-500:]


@needs_bash
def test_the_refusal_happens_before_any_dump_or_upload_is_attempted() -> None:
    """A late refusal would leave a dump on disk and spend a database read."""
    env = dict(os.environ)
    env.update({
        "RAMOS_BACKUP_URL": "postgresql://ramos_backup:x@127.0.0.1:1/ramos",
        "RAMOS_BACKUP_BUCKET": "example-bucket",
    })
    env.pop("RAMOS_BACKUP_KMS_KEY_ID", None)
    r = subprocess.run(
        [BASH, str(SCRIPT)], env=env, capture_output=True, text=True, timeout=120,
    )
    combined = r.stdout + r.stderr
    assert "uploading" not in combined, combined[-400:]
    assert "pg_dump:" not in combined, combined[-400:]


# =================================================== what must NOT have changed


def test_the_local_dump_is_still_kept_when_the_upload_fails() -> None:
    """The failed production dump is the reason this matters concretely.

    /var/lib/ramos-backups/ramos-20260916T180355Z.dump exists because of this
    line, and it is a verified dump of the real database.
    """
    cmd = _upload_command()
    assert "the local dump is kept at" in cmd, cmd


def test_the_verification_is_still_list_objects_v2_and_never_head_object() -> None:
    """HeadObject is authorised by s3:GetObject, which this role must not hold."""
    lines = _command_lines()
    assert any("list-objects-v2" in ln for ln in lines), (
        "the post-upload size verification is gone"
    )
    assert not [ln for ln in lines if "head-object" in ln], (
        "head-object needs s3:GetObject -- the permission deliberately withheld"
    )


def test_the_size_confirmation_still_compares_remote_against_local() -> None:
    lines = _command_lines()
    assert any('[ "$remote" = "$bytes" ]' in ln for ln in lines), lines[-20:]


# ========================================== the permissions behind the upload


def _template() -> dict:
    class Loader(yaml.SafeLoader):
        pass

    for tag in ("Ref", "Sub", "GetAtt", "Join", "Select", "Equals", "If",
                "FindInMap", "ImportValue", "Split", "Base64", "Condition",
                "And", "Or", "Not", "Cidr"):
        Loader.add_constructor(
            "!" + tag, lambda loader, node, t=tag: {t: _plain(loader, node)}
        )
    return yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader)


def _plain(loader, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


def _statements(policy_doc) -> list[dict]:
    stmts = policy_doc.get("Statement", [])
    return stmts if isinstance(stmts, list) else [stmts]


def _instance_role_statements() -> list[dict]:
    # Collected from every IAM role in the template rather than looked up by
    # name: a rename would otherwise make these tests silently vacuous, which is
    # the failure mode this module exists to catch elsewhere.
    res = _template()["Resources"]
    out: list[dict] = []
    for v in res.values():
        if v.get("Type") != "AWS::IAM::Role":
            continue
        for pol in v.get("Properties", {}).get("Policies", []):
            out.extend(_statements(pol.get("PolicyDocument", {})))
    assert out, "no IAM role policy statements found in the template"
    return out


def _actions(stmt) -> list[str]:
    a = stmt.get("Action", [])
    return [a] if isinstance(a, str) else list(a)


def test_the_multipart_sse_kms_permissions_are_present_and_unchanged() -> None:
    """MULTIPART SSE-KMS NEEDS kms:Decrypt AS WELL AS kms:GenerateDataKey.

    Verified from the template rather than assumed: the dump is ~85 MB and
    `aws s3 cp` goes multipart above 8 MB, so every night is a multipart upload
    and the data key is decrypted when the parts are assembled. This is the
    question "does naming the key need more permission?" answered -- it does
    not. Both grants already exist, on this very key, and naming it explicitly
    uses the same key the grant covers.
    """
    stmts = _instance_role_statements()
    kms = [s for s in stmts if any(a.startswith("kms:") for a in _actions(s))]
    assert kms, "the instance role has no KMS grant"
    actions = {a for s in kms for a in _actions(s)}
    assert "kms:GenerateDataKey" in actions, actions
    assert "kms:Decrypt" in actions, (
        "kms:Decrypt is required for multipart SSE-KMS -- without it the upload "
        f"fails part way through once the dump exceeds 8 MB. Found: {actions}"
    )
    # Scoped to S3 acting for this role, never to the role directly.
    assert any(
        "s3." in str(s.get("Condition", {})) for s in kms
    ), "the KMS grant has lost its kms:ViaService restriction"


def test_the_upload_permissions_are_present_and_still_write_only() -> None:
    stmts = _instance_role_statements()
    s3_actions = {
        a for s in stmts for a in _actions(s) if a.startswith("s3:")
    }
    assert "s3:PutObject" in s3_actions
    assert "s3:AbortMultipartUpload" in s3_actions, (
        "a failed multipart upload cannot be cleaned up without this"
    )
    assert "s3:ListBucket" in s3_actions, "the size verification needs it"

    forbidden = {
        "s3:GetObject", "s3:GetObjectVersion", "s3:DeleteObject",
        "s3:DeleteObjectVersion", "s3:DeleteBucket", "s3:*",
    }
    leaked = s3_actions & forbidden
    assert not leaked, (
        f"the instance must not be able to read or delete its own backups: {leaked}"
    )
    assert not any(a.endswith("*") and a != "s3:*" for a in s3_actions), s3_actions


def test_no_new_permission_was_added_for_this_fix() -> None:
    """Naming the key is not a privilege change.

    The set is pinned exactly, so a future "just add GetObject to debug it"
    fails here rather than in a review nobody runs.
    """
    stmts = _instance_role_statements()
    got = {a for s in stmts for a in _actions(s)
           if a.startswith(("s3:", "kms:"))}
    assert got == {
        "s3:PutObject", "s3:AbortMultipartUpload", "s3:ListBucket",
        "kms:GenerateDataKey", "kms:Decrypt",
    }, got


# ================================================== the bucket policy is intact


def _bucket_policy_statements() -> list[dict]:
    res = _template()["Resources"]
    pol = next(v for v in res.values() if v.get("Type") == "AWS::S3::BucketPolicy")
    return _statements(pol["Properties"]["PolicyDocument"])


def test_the_bucket_policy_deny_statements_are_unchanged() -> None:
    """THE POLICY WAS NOT THE DEFECT AND MUST NOT BE RELAXED.

    Loosening either statement would re-admit SSE under the AWS-managed
    `aws/s3` key -- a key this deployment's grants do not govern -- which is the
    tempting "fix" that makes the error go away and silently changes who can
    read a backup.
    """
    stmts = {s.get("Sid"): s for s in _bucket_policy_statements()}
    assert "DenyUnencryptedOrNonKmsUploads" in stmts
    assert "DenyWrongEncryptionKey" in stmts
    assert "DenyInsecureTransport" in stmts

    for sid in ("DenyUnencryptedOrNonKmsUploads", "DenyWrongEncryptionKey"):
        s = stmts[sid]
        assert s["Effect"] == "Deny", s
        assert "StringNotEqualsIfExists" in s["Condition"], (
            f"{sid} no longer uses IfExists -- a request with the condition key "
            "absent would then be denied on a correctly encrypted object"
        )

    algo = stmts["DenyUnencryptedOrNonKmsUploads"]["Condition"][
        "StringNotEqualsIfExists"]["s3:x-amz-server-side-encryption"]
    assert algo == "aws:kms", algo

    key = stmts["DenyWrongEncryptionKey"]["Condition"][
        "StringNotEqualsIfExists"]["s3:x-amz-server-side-encryption-aws-kms-key-id"]
    assert "EncryptionKey" in str(key), (
        f"the required key is no longer this stack's CMK: {key}"
    )


def test_the_key_arn_is_published_as_a_stack_output() -> None:
    """The configuration source. Without this output an operator cannot fill in
    RAMOS_BACKUP_KMS_KEY_ID without going to the console."""
    outputs = _template()["Outputs"]
    assert "KmsKeyArn" in outputs, sorted(outputs)
    assert "EncryptionKey" in str(outputs["KmsKeyArn"]["Value"])
    assert outputs["KmsKeyArn"].get("Description"), (
        "a consumed output with no description reads as a diagnostic one"
    )


def test_the_operator_documentation_provisions_the_variable() -> None:
    """A required variable nobody is told to set is a broken deployment."""
    readme = (ROOT / "deploy" / "aws" / "README.md").read_text(encoding="utf-8")
    assert "RAMOS_BACKUP_KMS_KEY_ID" in readme
    assert "KmsKeyArn" in readme
    example = (ROOT / "deploy" / "aws" / "production.env.example").read_text(
        encoding="utf-8"
    )
    assert "RAMOS_BACKUP_KMS_KEY_ID" in example
