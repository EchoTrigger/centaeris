"""One-shot private-network RustFS provisioning. Never pass secret keys in argv."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, EndpointConnectionError

ENDPOINT = "http://rustfs:9000"


def client(key, secret):
    return boto3.client("s3", endpoint_url=ENDPOINT, region_name=os.environ["ARTIFACT_S3_REGION"],
                        aws_access_key_id=key, aws_secret_access_key=secret,
                        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 2},
                                      connect_timeout=3, read_timeout=10))


def bucket_ready(root, bucket):
    for attempt in range(30):
        try:
            buckets = {item["Name"] for item in root.list_buckets()["Buckets"]}
            break
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] not in (500, 502, 503, 504) or attempt == 29:
                raise
            time.sleep(2)
        except EndpointConnectionError:
            if attempt == 29:
                raise
            time.sleep(2)
    if buckets - {bucket}:
        raise ValueError("Unexpected buckets")
    if not buckets:
        root.create_bucket(Bucket=bucket)
    status = root.get_bucket_versioning(Bucket=bucket).get("Status")
    if status == "Enabled":
        return
    if status or root.list_objects_v2(Bucket=bucket, MaxKeys=1).get("Contents"):
        raise ValueError("Refusing to change a populated or suspended bucket")
    root.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})


def policy(bucket):
    arn = f"arn:aws:s3:::{bucket}"
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["s3:GetBucketVersioning"], "Resource": [arn]},
        {"Effect": "Allow", "Action": ["s3:GetObject", "s3:GetObjectVersion",
                                        "s3:PutObject", "s3:DeleteObjectVersion"], "Resource": [arn + "/*"]},
    ]}


def provision(admin, user, bucket):
    name = "centaeris-artifacts"
    desired = policy(bucket)
    if name not in admin("policy", "list", "local")["policies"]:
        Path("policy.json").write_text(json.dumps(desired))
        admin("policy", "create", "local", name, "policy.json")
    actual = admin("policy", "info", "local", name)["policy"]["policy"]
    for statement in actual["Statement"] + desired["Statement"]:
        statement["Action"].sort()
    if actual != desired:
        raise ValueError("Unexpected policy")
    if user not in {item["accessKey"] for item in admin("user", "list", "local")["users"]}:
        admin("user", "add", "local", user, "--secret-from-env", "ARTIFACT_SECRET")
    identity = admin("user", "info", "local", user)
    if identity["status"] != "enabled" or identity["memberOf"] or identity["policies"] not in ([], [name]):
        raise ValueError("Unexpected service identity")
    if not identity["policies"]:
        admin("policy", "attach", "local", name, "--user", user)


def probe(service, bucket):
    if service.get_bucket_versioning(Bucket=bucket).get("Status") != "Enabled":
        raise ValueError("Bucket versioning missing")
    try:
        service.list_buckets()
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 403:
            raise
    else:
        raise ValueError("Excessive permissions")
    try:
        service.get_bucket_versioning(Bucket="outside-" + secrets.token_hex(12))
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 403:
            raise
    else:
        raise ValueError("Unexpected access outside the Artifact bucket")
    obj = {"Bucket": bucket, "Key": f".installation/{secrets.token_hex(20)}"}
    body = secrets.token_bytes(32)
    version = service.put_object(**obj, Body=body, IfNoneMatch="*")["VersionId"]
    if not version or version == "null":
        raise ValueError("Missing version")
    try:
        if service.get_object(**obj, VersionId=version)["Body"].read() != body:
            raise ValueError("Readback mismatch")
    finally:
        service.delete_object(**obj, VersionId=version)


def main():
    access, secret = os.environ["RUSTFS_ROOT_ACCESS_KEY"], os.environ["RUSTFS_ROOT_SECRET_KEY"]
    user, password = os.environ["ARTIFACT_S3_ACCESS_KEY_ID"], os.environ["ARTIFACT_S3_SECRET_ACCESS_KEY"]
    bucket = os.environ["ARTIFACT_S3_BUCKET"]
    if not all((access, secret, user, password, bucket)) or access == user or secret == password:
        raise ValueError("Separate credentials required")
    bucket_ready(client(access, secret), bucket)
    with tempfile.TemporaryDirectory() as home:
        def admin(*args):
            env = {"HOME": home, "RC_HOST_local": f"http://{quote(access, safe='')}:{quote(secret, safe='')}@rustfs:9000"}
            if "--secret-from-env" in args:
                env["ARTIFACT_SECRET"] = password
            response = subprocess.run(["/opt/rc", "admin", *args, "--json"], env=env, capture_output=True,
                                      check=True, timeout=30)
            return json.loads(response.stdout) if args[1] in ("list", "info") else None

        os.chdir(home)
        provision(admin, user, bucket)
        os.chdir("/")
    probe(client(user, password), bucket)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # SDK errors and CLI output can contain credentials.
        sys.exit(f"RustFS initialization refused ({type(error).__name__}). Check IAM, bucket versioning and connectivity.")
    print("Versioned Artifact storage verified.")
