import os
import tempfile
from pathlib import Path


class FileArchive:
    def __init__(self, directory):
        self.directory = Path(directory)

    def put(self, key, text):
        target = self.directory / key
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False, mode="w", encoding="utf-8",
                                         newline="") as temporary:
            path = Path(temporary.name)
            try:
                temporary.write(text)
                temporary.close()
                os.replace(path, target)
            finally:
                path.unlink(missing_ok=True)

    def delete(self, key):
        (self.directory / key).unlink(missing_ok=True)


class S3Archive:
    def __init__(self, config):
        import boto3
        from botocore.config import Config

        self.client = boto3.client("s3", endpoint_url=config.archive_endpoint or None,
                                   config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 1}))
        self.bucket = config.archive_bucket

    def put(self, key, text):
        self.client.put_object(Bucket=self.bucket, Key=key, Body=text.encode("utf-8"),
                               ContentType="text/plain; charset=utf-8")

    def delete(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=key)


def archive_for(config):
    return S3Archive(config) if config.archive_bucket else FileArchive(config.archive_dir)
