"""Download Brightbean at one commit or branch: get_brightbean.py <ref> <new directory>."""

import io
import re
import sys
import tarfile
import urllib.request
from pathlib import Path

REPOSITORY = "eh-dima-dima/brightbean-chat"


def main(ref: str, target: str) -> None:
    if not re.fullmatch(r"[\w./-]+", ref):
        sys.exit("Not a valid ref.")
    folder = Path(target)
    if folder.exists():
        sys.exit(f"{folder} exists already.")
    url = f"https://codeload.github.com/{REPOSITORY}/tar.gz/{ref}"
    with urllib.request.urlopen(url, timeout=120) as answer:  # noqa: S310  (a fixed https address)
        data = answer.read()
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        members = []
        for member in archive.getmembers():
            _, _, member.name = member.name.partition("/")
            if member.name:
                members.append(member)
        archive.extractall(folder, members=members, filter="data")


if __name__ == "__main__":
    main(*sys.argv[1:3])
