"""Deploy the four backend services to AWS Lambda with public function URLs.

Run from backend/ with the AWS CLI signed in: python -m scripts.deploy_lambda
Safe to rerun: it creates what is missing and updates the rest.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from kakimetch_common.config import get_database_url, get_mapbox_access_token

BACKEND = Path(__file__).resolve().parents[1]
SERVICES = ("assessment", "matching", "registry", "scheduling")
REGION = os.getenv("AWS_REGION", "ap-southeast-1")
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://kakimetch.vercel.app")
ROLE = "kakimetch-lambda"
HANDLER = """from mangum import Mangum

from app.main import app

handler = Mangum(app, lifespan="off")
"""
TRUST_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"Service": "lambda.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    ],
}


def aws(*args: str, ignore: str | None = None) -> dict | None:
    """Run an AWS CLI command; return None if it fails with the `ignore` error."""
    result = subprocess.run(
        ["aws", *args, "--region", REGION, "--output", "json"],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return json.loads(result.stdout or "{}")
    if ignore and ignore in result.stderr:
        return None
    sys.exit(f"aws {' '.join(args[:2])} failed: {result.stderr.strip()}")


def ensure_role() -> str:
    role = aws("iam", "get-role", "--role-name", ROLE, ignore="NoSuchEntity")
    if role is None:
        role = aws(
            "iam",
            "create-role",
            "--role-name",
            ROLE,
            "--assume-role-policy-document",
            json.dumps(TRUST_POLICY),
        )
        time.sleep(10)  # A new role takes a few seconds to become assumable.
    aws(
        "iam",
        "attach-role-policy",
        "--role-name",
        ROLE,
        "--policy-arn",
        "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
    )
    return role["Role"]["Arn"]


def build(service: str, workdir: Path) -> Path:
    """Bundle the service, shared library and Linux arm64 wheels into a zip."""
    package = workdir / service
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--quiet"]
        + ["--disable-pip-version-check", "--target", str(package)]
        + [
            "--platform",
            "manylinux2014_aarch64",
            "--platform",
            "manylinux_2_28_aarch64",
        ]
        + ["--python-version", "3.12", "--only-binary=:all:"]
        + ["psycopg2-binary", "python-dotenv", "mangum"]
        + ["-r", str(BACKEND / "services" / service / "requirements.txt")],
        check=True,
    )
    # OR-Tools pulls these in but its routing solver never imports them, and with
    # them the scheduling package is over Lambda's 250 MB limit.
    for unused in ("pandas", "numpy", "numpy.libs"):
        shutil.rmtree(package / unused, ignore_errors=True)
    skip = shutil.ignore_patterns("__pycache__")
    common = BACKEND / "libs" / "kakimetch_common" / "kakimetch_common"
    shutil.copytree(common, package / "kakimetch_common", ignore=skip)
    shutil.copytree(
        BACKEND / "services" / service / "app", package / "app", ignore=skip
    )
    (package / "lambda_handler.py").write_text(HANDLER)
    return Path(shutil.make_archive(str(package), "zip", package))


def deploy(service: str, role_arn: str, env_file: Path, archive: Path) -> str:
    name = f"kakimetch-{service}"
    target = ("--function-name", name)
    settings = (
        *("--runtime", "python3.12", "--handler", "lambda_handler.handler"),
        *("--role", role_arn, "--timeout", "60", "--memory-size", "1024"),
        *("--environment", f"file://{env_file.as_posix()}"),
    )
    code = ("--zip-file", f"fileb://{archive.as_posix()}", "--architectures", "arm64")

    exists = aws("lambda", "get-function", *target, ignore="ResourceNotFound")
    if exists:
        aws("lambda", "update-function-code", *target, *code)
        aws("lambda", "wait", "function-updated-v2", *target)
        aws("lambda", "update-function-configuration", *target, *settings)
        aws("lambda", "wait", "function-updated-v2", *target)
    else:
        aws("lambda", "create-function", *target, *settings, *code)
        aws("lambda", "wait", "function-active-v2", *target)

    log_group = ("--log-group-name", f"/aws/lambda/{name}")
    aws("logs", "create-log-group", *log_group, ignore="ResourceAlreadyExists")
    aws("logs", "put-retention-policy", *log_group, "--retention-in-days", "14")

    # CORS is handled by the app, so it is deliberately not set on the URL too.
    aws(
        *("lambda", "create-function-url-config", *target, "--auth-type", "NONE"),
        ignore="ResourceConflict",
    )
    # Public function URLs need both permissions.
    public = ("lambda", "add-permission", *target, "--principal", "*")
    aws(
        *(*public, "--statement-id", "public-url"),
        *("--action", "lambda:InvokeFunctionUrl"),
        *("--function-url-auth-type", "NONE"),
        ignore="ResourceConflict",
    )
    aws(
        *(*public, "--statement-id", "public-invoke"),
        *("--action", "lambda:InvokeFunction", "--invoked-via-function-url"),
        ignore="ResourceConflict",
    )
    config = aws("lambda", "get-function-url-config", *target)
    return config["FunctionUrl"].rstrip("/")


def main() -> None:
    variables = {"DATABASE_URL": get_database_url(), "FRONTEND_URL": FRONTEND_URL}
    if token := get_mapbox_access_token():
        variables["MAPBOX_ACCESS_TOKEN"] = token
    role_arn = ensure_role()
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        env_file = workdir / "env.json"
        env_file.write_text(json.dumps({"Variables": variables}))
        for service in SERVICES:
            url = deploy(service, role_arn, env_file, build(service, workdir))
            print(f"NEXT_PUBLIC_{service.upper()}_API_URL={url}", flush=True)


if __name__ == "__main__":
    main()
