"""Packaging and deployment of the SAM15 annotation terminal to Yandex Cloud.

Commands:
    package                          build the function ZIP under deploy/
    deploy --campaign pilot [--yes]  terraform init/validate (+ apply with --yes)
    outputs [--campaign pilot]       print nonsecret deployment outputs

No credentials are stored here or in the Terraform module: Terraform picks up
YC_TOKEN / YC_IAM_TOKEN or instance metadata, and the function authenticates
to YDB through its service account metadata credentials.
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

SAM15_ROOT = Path(__file__).resolve().parents[1]
INFRA_DIR = SAM15_ROOT / "infra" / "main"
DEPLOY_DIR = SAM15_ROOT / "deploy"
BUILD_DIR = DEPLOY_DIR / "build"
PACKAGE_NAME = "sam15-function.zip"
PACKAGE_PATH = DEPLOY_DIR / PACKAGE_NAME
HANDLER = "sam_terminal.handler.handler"
REQUIREMENTS = SAM15_ROOT / "requirements.txt"
OUTPUT_NAMES = ("base_url", "database", "endpoint", "function_id", "bucket")
CAMPAIGNS = ("pilot", "main")
FIXED_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("package", help="build the function ZIP under deploy/")

    deploy = commands.add_parser("deploy", help="terraform init/validate/apply")
    deploy.add_argument("--campaign", choices=CAMPAIGNS, required=True)
    deploy.add_argument("--bucket-name", help="override the bucket_name Terraform variable")
    deploy.add_argument(
        "--no-logging",
        action="store_true",
        help="deploy with enable_logging=false (no Cloud Logging group; use only while the Logging API is unavailable)",
    )
    deploy.add_argument(
        "--yes",
        action="store_true",
        help="actually run terraform apply (without this flag only init/validate/plan run)",
    )

    outputs = commands.add_parser("outputs", help="print nonsecret Terraform outputs")
    outputs.add_argument("--campaign", choices=CAMPAIGNS)
    return parser.parse_args(argv)


def _terraform():
    binary = os.environ.get("TERRAFORM") or shutil.which("terraform")
    if not binary:
        raise RuntimeError("terraform binary not found; install it or set TERRAFORM")
    return binary


def _run(command, **kwargs):
    print("+ " + " ".join(str(part) for part in command))
    return subprocess.run(command, cwd=SAM15_ROOT, check=False, **kwargs)


def _terraform_run(arguments):
    result = _run([_terraform(), f"-chdir={INFRA_DIR}", *arguments])
    if result.returncode != 0:
        raise RuntimeError(f"terraform {' '.join(arguments)} failed with code {result.returncode}")


def _copy_function_sources(build_dir):
    shutil.copytree(
        SAM15_ROOT / "src" / "sam_terminal",
        build_dir / "sam_terminal",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )


def _install_dependencies(build_dir):
    result = _run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--no-compile",
            "-r",
            str(REQUIREMENTS),
            "--target",
            str(build_dir),
        ]
    )
    if result.returncode != 0:
        raise RuntimeError("pip install of runtime dependencies failed")


def _zip_members(build_dir):
    members = []
    for path in sorted(build_dir.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(build_dir)
        if "__pycache__" in relative.parts or relative.suffix == ".pyc":
            continue
        if relative.parts[0] == "bin":
            continue
        members.append((relative.as_posix(), path))
    return sorted(members)


def _check_package_platform():
    problems = []
    if sys.platform != "linux":
        problems.append(f"OS is {sys.platform!r}, need 'linux'")
    machine = platform.machine().lower()
    if machine not in ("x86_64", "amd64"):
        problems.append(f"CPU is {machine!r}, need 'x86_64'")
    if sys.version_info[:2] != (3, 12):
        problems.append(f"Python is {platform.python_version()}, need 3.12")
    if problems:
        raise RuntimeError(
            "package must run on Linux x86_64 with Python 3.12 (the Cloud Function "
            "runtime): pip installs binary wheels (grpcio) for the operator's own "
            "platform, so a ZIP built elsewhere fails at import in the cloud. Got: "
            + "; ".join(problems)
        )


def _build_package():
    _check_package_platform()
    shutil.rmtree(BUILD_DIR, ignore_errors=True)
    BUILD_DIR.mkdir(parents=True)
    _copy_function_sources(BUILD_DIR)
    _install_dependencies(BUILD_DIR)

    members = _zip_members(BUILD_DIR)
    DEPLOY_DIR.mkdir(exist_ok=True)
    with zipfile.ZipFile(PACKAGE_PATH, "w", zipfile.ZIP_DEFLATED) as archive:
        for arcname, path in members:
            info = zipfile.ZipInfo(arcname, date_time=FIXED_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())

    names = {arcname for arcname, _ in members}
    if "sam_terminal/handler.py" not in names or "ydb/__init__.py" not in names:
        raise RuntimeError("package is missing the handler module or the ydb SDK")
    digest = hashlib.sha256(PACKAGE_PATH.read_bytes()).hexdigest()
    print(f"handler: {HANDLER}")
    print(f"wrote {PACKAGE_PATH} ({len(members)} files, {PACKAGE_PATH.stat().st_size} bytes)")
    print(f"sha256: {digest}")
    return digest


def cmd_package():
    _build_package()
    return 0


def _check_variable_sources(campaign, bucket_name):
    tfvars = INFRA_DIR / "terraform.tfvars"
    missing = [
        name
        for name in ("folder_id", "cloud_id")
        if not os.environ.get(f"TF_VAR_{name}") and not tfvars.is_file()
    ]
    if missing and not tfvars.is_file():
        raise RuntimeError(
            "set TF_VAR_folder_id / TF_VAR_cloud_id or create sam15/infra/main/terraform.tfvars "
            "(see sam15/docs/SAM15-TERMINAL.md)"
        )
    if not bucket_name and not os.environ.get("TF_VAR_bucket_name") and not tfvars.is_file():
        raise RuntimeError(
            "set TF_VAR_bucket_name, pass --bucket-name, or create sam15/infra/main/terraform.tfvars"
        )


def _var_arguments(campaign, bucket_name, version, enable_logging=True):
    arguments = ["-var", f"campaign={campaign}", "-var", f"function_version={version}"]
    if bucket_name:
        arguments += ["-var", f"bucket_name={bucket_name}"]
    if not enable_logging:
        arguments += ["-var", "enable_logging=false"]
    return arguments


def cmd_deploy(args):
    digest = _build_package()
    _check_variable_sources(args.campaign, args.bucket_name)
    variables = _var_arguments(args.campaign, args.bucket_name, digest, enable_logging=not args.no_logging)
    backend_config = INFRA_DIR / "backend.hcl"
    if not backend_config.is_file():
        raise RuntimeError(
            "sam15/infra/main/backend.hcl is required for the s3 state backend "
            "(see sam15/docs/SAM15-TERMINAL.md, section «Состояние Terraform»)"
        )
    _terraform_run(["init", "-input=false", f"-backend-config={backend_config}"])
    _terraform_run(["workspace", "select", "-or-create", args.campaign])
    _terraform_run(["validate"])
    if not args.yes:
        _terraform_run(["plan", "-input=false", *variables])
        print("plan only: re-run with --yes to apply")
        return 0
    _terraform_run(["apply", "-input=false", "-auto-approve", *variables])
    print(f"deployed campaign {args.campaign}; run: sam15/scripts/deploy.py outputs --campaign {args.campaign}")
    return 0


def cmd_outputs(args):
    if args.campaign:
        _terraform_run(["workspace", "select", args.campaign])
    result = subprocess.run(
        [_terraform(), f"-chdir={INFRA_DIR}", "output", "-json"],
        cwd=SAM15_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
        raise RuntimeError("terraform output failed; is the campaign deployed?")
    outputs = json.loads(result.stdout)
    for name in OUTPUT_NAMES:
        if name in outputs:
            print(f"{name} = {outputs[name]['value']}")
    return 0


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command == "package":
            return cmd_package()
        if args.command == "deploy":
            return cmd_deploy(args)
        return cmd_outputs(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
