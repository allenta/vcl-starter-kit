#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

"""
Utility to simplify the interaction with Varnish Controller, to work around
some of its limitations (e.g., limited support for VCL hierarchies), and to
generate an 'environment.vcl' that dynamically adapts a single VCL to multiple
environments. It covers three deployment workflows:

  - Git-based automatic deployments: 'build' creates the files to commit to the
    Git repository linked to a VCLGroup.
    + Git integrations support folders, but VCL is joined into a single file
      for consistency and simplicity.
    + Because of the joining, only non-VCL files in the root folder are
      considered alongside the main VCL.
    + The joined VCL and non-VCL files should be pushed to a folder in the
      Git repository linked to the VCLGroup.

  - Traditional automatic deployments: 'upload' runs 'build', then pushes new
    versions to Varnish Controller, which are then deployed automatically if a
    VCLGroup is tracking their latest versions.
    + Single-level VCL hierarchies are supported, but VCL is still joined into
      a single file for consistency and simplicity.
    + Non-VCL files that should go alongside the main VCL must be selected
      manually in the Controller.

  - Traditional manual deployments: 'deploy' runs 'upload', then deploys the
    uploaded files to a VCLGroup.
    + The same considerations as automatic deployments apply here, except that
      the non-VCL files to include are selected automatically as part of the
      deployment process automated by this utility.

Usage:

    ./manage-controller.py --help

    ./manage-controller.py build \
        --env-id pro --env-dc ES --env-az A \
        --output /tmp/build \
        path/to/main.vcl

    ./manage-controller.py upload \
        --env-id pro --env-dc ES --env-az A \
        --name pro.vcl \
        path/to/main.vcl

    ./manage-controller.py deploy \
        --env-id pro --env-dc ES --env-az A \
        --name pro.vcl \
        --group pro-vcl-group \
        path/to/main.vcl

The only external requirements are uv and the Varnish Controller CLI ('vcli') in
$PATH. The password can only be set through the $VARNISH_CONTROLLER_CLI_PASSWORD
environment variable, which 'vcli' reads by itself. Every execution logs in
again, so an expired 'vcli' session is never an issue.

'build' writes into the '--output' folder (created if needed, must be empty) the
joined VCL as 'main.vcl', plus a copy of every non-VCL file found next to the
root VCL (top level only, hidden files ignored), e.g., CSV files read from VCL.

'upload' runs 'build' into a temporary folder and uploads each resulting file:
the VCL with the name given in '--name', any other file with its own name. Each
upload is a new version of the file if it already exists in Varnish Controller,
or a new file otherwise. Nothing is deployed, unless the files are already used
by a VCLGroup tracking the latest versions.

'deploy' runs 'upload' and deploys the exact versions just uploaded to an
existing VCLGroup: the VCL as the main VCL, and any other file as an include.
Included files end up next to the main VCL on the servers. The VCLGroup must
already use '--name' as main VCL (or have none yet): switching the main VCL of a
VCLGroup is a manual change in Varnish Controller. It waits for the deployment
to finish, and fails unless the deployment succeeded on every agent.

How the VCL is built:

  - The root VCL (a mandatory argument) and every file it includes are joined
    into a single VCL file, with a header recording the Git commit, author,
    message, and whether the working tree had uncommitted changes. This is
    required to work around the lack of support for multi-level hierarchies in
    Varnish Controller. When not required (e.g., multiple VCL files in the root
    folder or Git-based automatic deployments), the joining step is still
    performed: metadata header, simplicity, etc.

  - Includes are resolved the same way 'varnishd' resolves them using the folder
    containing the root VCL as the first 'vcl_path' entry (e.g.
    'include "foo/main.vcl";' is relative to that folder, no matter which file
    includes it). Includes not found locally (e.g., 'cluster.vcl' or
    'vha6/vha_auto.vcl', shipped with Varnish Enterprise) and absolute includes
    are left untouched: they are expected to exist on the servers, just like
    VMODs.

  - 'environment.vcl' is always generated from '--env-*', replacing any
    'environment.vcl' next to the root VCL. It defines the 'environment' kvstore
    and includes 'environment-<id>.vcl', which must exist next to the root VCL.

A few things to keep in mind for non-VCL files (i.e., VCLGroup includes):

  - VCLGroup includes are a bit tricky in Varnish Controller. This utility
    assumes that (1) they are only non-VCL files (like a CSV used by a VMOD);
    and (2) their names are unique across environments (e.g., 'acl-pro.csv') or
    have identical content across environments.

Formatting (no project config needed, ruff defaults apply):

    uvx --quiet ruff format manage-controller.py
"""

import argparse
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

ENVIRONMENT_VCL = "environment.vcl"
BUILD_VCL = "main.vcl"
ENV_VALUE_RE = re.compile(r"[A-Za-z0-9_.-]+")
VCL_INCLUDE_RE = re.compile(r'^\s*include\s+"(?P<path>[^"]+)"\s*;')
# 'mainVCL' in 'vcli vclgroup ls' output, e.g., '(11)pro.vcl[2]'.
GROUP_MAIN_VCL_RE = re.compile(r"\(\d+\)(?P<name>.+)\[\d+\]")
HEADER_WIDTH = 78

logger = logging.getLogger("manage-controller")


class Error(Exception):
    """Expected failure: reported without a traceback."""


###############################################################################
# VCL
###############################################################################


@dataclass(frozen=True)
class GitInfo:
    commit: str
    author: str
    subject: str
    dirty: bool


def git_info(path: Path) -> GitInfo | None:
    """Return info about the last commit touching 'path', if under Git."""
    try:
        log = subprocess.run(
            [
                "git",
                "-C",
                path,
                "log",
                "-1",
                "--format=%H%n%an <%ae>%n%s",
                "--",
                ".",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        status = subprocess.run(
            ["git", "-C", path, "status", "--porcelain", "--", "."],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        logger.warning("Unable to retrieve Git info for %s: %s", path, e)
        return None
    if len(log) < 3:
        return None
    return GitInfo(
        commit=log[0],
        author=log[1],
        subject=log[2],
        dirty=bool(status.strip()),
    )


@dataclass(frozen=True)
class Environment:
    """Deployment context rendered as 'environment.vcl'."""

    id: str
    dc: str
    az: str

    @property
    def include(self) -> str:
        return f"environment-{self.id}.vcl"

    def vcl(self) -> str:
        return textwrap.dedent(f"""\
            # Automatically generated. DO **NOT** EDIT!

            sub vcl_init {{
                new environment = kvstore.init();
                environment.set("id", "{self.id}");
                environment.set("dc", "{self.dc}");
                environment.set("az", "{self.az}");
            }}

            include "{self.include}";
            """)


def join_vcl(
    root: Path,
    path: Path,
    out: TextIO,
    environment: Environment,
    stack: tuple[Path, ...] = (),
) -> None:
    """Write 'path' to 'out', recursively replacing local includes with their
    contents. 'environment.vcl' is replaced by the generated one."""
    relative = str(path.relative_to(root))
    if path in stack:
        chain = " -> ".join(str(p.relative_to(root)) for p in stack)
        raise Error(f"Include cycle detected: {chain} -> {relative}")
    if relative == ENVIRONMENT_VCL:
        lines = environment.vcl().splitlines(keepends=True)
    else:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for lineno, line in enumerate(lines, start=1):
        match = VCL_INCLUDE_RE.match(line)
        target = (root / match["path"]).resolve() if match else None
        if target is None:
            out.write(line)
        elif target.is_relative_to(root) and (
            target.is_file() or target == root / ENVIRONMENT_VCL
        ):
            logger.debug(
                "Including %s (from %s:%d)", target.relative_to(root), relative, lineno
            )
            join_vcl(root, target, out, environment, (*stack, path))
        else:
            logger.info(
                "Keeping external include %r (%s:%d)", match["path"], relative, lineno
            )
            out.write(line)
    if lines and not lines[-1].endswith("\n"):
        out.write("\n")


def assets(root: Path) -> list[Path]:
    """Non-VCL files next to the root VCL (top level only, no hidden files)."""
    return sorted(
        path
        for path in root.iterdir()
        if path.is_file() and path.suffix != ".vcl" and not path.name.startswith(".")
    )


@dataclass(frozen=True)
class Build:
    info: GitInfo | None
    author: str | None
    message: str | None
    vcl: Path
    assets: list[Path]

    @property
    def description(self) -> str:
        """E.g., 'Fix ACL (3f2a1b9c0d1e, dirty) by Alice'. Never empty: 'file add'
        and 'file new' use different defaults, and Varnish Controller considers
        the description when deciding whether a new version is needed."""
        parts = [self.message or "-"]
        if self.info is not None:
            dirty = ", dirty" if self.info.dirty else ""
            parts.append(f"({self.info.commit[:12]}{dirty})")
        if self.author:
            parts.append(f"by {self.author}")
        return " ".join(parts)


def build(
    file: Path,
    output: Path,
    *,
    environment: Environment,
    author: str | None = None,
    message: str | None = None,
) -> Build:
    """Write the joined VCL and a copy of the assets into 'output'."""
    root = file.parent
    if not (root / environment.include).is_file():
        raise Error(
            f"Unknown environment {environment.id!r}: "
            f"no '{environment.include}' next to the root VCL"
        )
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise Error(f"Output folder {str(output)!r} is not empty")

    info = git_info(root)
    if info is not None:
        if info.dirty:
            logger.warning("Uncommitted changes in %s", root)
        author = author or info.author
        message = message or info.subject

    # No timestamps: building the same sources twice must produce the same VCL,
    # so that Varnish Controller doesn't create a new version when uploading it.
    # Joined in memory: a failure must not leave a partial VCL in 'output'.
    out = io.StringIO()
    out.write("##\n## Automatically generated. DO **NOT** EDIT!\n##\n")
    commit = f"{info.commit}{' (dirty)' if info.dirty else ''}" if info else "-"
    for key, value in [
        ("Commit", commit),
        ("Author", author or "-"),
        ("Message", message or "-"),
    ]:
        out.writelines(
            f"{line}\n"
            for line in textwrap.wrap(
                f"- {key}: {value}",
                width=HEADER_WIDTH,
                initial_indent="##   ",
                subsequent_indent="##     ",
                break_long_words=False,
            )
        )
    out.write("##\n\n")
    join_vcl(root, file, out, environment)
    vcl = output / BUILD_VCL
    vcl.write_text(out.getvalue(), encoding="utf-8")

    copies = []
    for asset in assets(root):
        logger.debug("Copying %s", asset.name)
        copies.append(Path(shutil.copy2(asset, output / asset.name)))
    return Build(info=info, author=author, message=message, vcl=vcl, assets=copies)


###############################################################################
# CONTROLLER
###############################################################################


class VCLI:
    """Thin wrapper around the Varnish Controller CLI."""

    def __init__(self, config: Path | None = None):
        self.binary = shutil.which("vcli")
        if self.binary is None:
            raise Error("Varnish Controller CLI ('vcli') not found in $PATH")
        self.global_flags = ["--json"]
        if config is not None:
            self.global_flags += ["--config", str(config)]

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        command = [
            self.binary,
            *map(str, args),
            *self.global_flags,
            *(
                f"--{k.replace('_', '-')}"
                if v is True
                else f"--{k.replace('_', '-')}={v}"
                for k, v in kwargs.items()
                if v is not None and v is not False
            ),
        ]
        logger.debug("Running: %s", " ".join(command))
        result = subprocess.run(
            command,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            output = (result.stderr or result.stdout).strip()
            raise Error(f"'vcli {' '.join(map(str, args))}' failed:\n{output}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def login(self, endpoint: str, organization: str | None, username: str) -> None:
        self("login", endpoint, organization=organization, username=username)

    def find(self, kind: str, name: str) -> dict[str, Any] | None:
        """Return the 'kind' ('file', 'vclgroup') named 'name', if any."""
        # The filter isn't necessarily an exact match: double check the name.
        items = [
            item
            for item in self(kind, "ls", filter=f"name={name}", accept_empty=True) or []
            if item.get("name") == name
        ]
        if len(items) > 1:
            ids = ", ".join(str(item.get("id")) for item in items)
            raise Error(f"Several {kind}s named {name!r} (ids: {ids})")
        return items[0] if items else None

    def file(self, name: str) -> str | None:
        """Return the id of the file named 'name', if any."""
        file = self.find("file", name)
        return str(file["id"]) if file else None

    def put(self, name: str, path: Path, descr: str) -> dict[str, Any]:
        """Upload 'path' as file 'name': a new version if it already exists and
        its contents changed."""
        existing = self.file(name)
        if existing is None:
            file = self("file", "add", name, path, descr=descr)[0]
            logger.info("File %r (%s) created: version 1", name, file["fileID"])
            return file
        # 'file new' doesn't tell whether a new version was created: compare
        # with the latest version before uploading.
        previous = max(int(v["version"]) for v in self("file", "versions", existing))
        file = self("file", "new", existing, file=path, descr=descr)[0]
        if int(file["version"]) == previous:
            logger.info("File %r (%s) unchanged: version %d", name, existing, previous)
        else:
            logger.info(
                "File %r (%s) updated: version %d → %s",
                name,
                existing,
                previous,
                file["version"],
            )
        return file


###############################################################################
# COMMANDS
###############################################################################


def environment_from(options: argparse.Namespace) -> Environment:
    return Environment(id=options.env_id, dc=options.env_dc, az=options.env_az)


def command_build(options: argparse.Namespace) -> None:
    result = build(
        options.file,
        options.output,
        author=options.author,
        message=options.message,
        environment=environment_from(options),
    )
    for path in (result.vcl, *result.assets):
        logger.info("Generated %s", path)


def connect(options: argparse.Namespace) -> VCLI:
    vcli = VCLI(options.config)
    vcli.login(options.endpoint, options.organization, options.username)
    return vcli


def upload(vcli: VCLI, options: argparse.Namespace) -> list[dict[str, Any]]:
    """Build and upload the resulting files. Returns the uploaded versions, the
    main VCL first."""
    with tempfile.TemporaryDirectory() as tmpdir:
        result = build(
            options.file,
            Path(tmpdir),
            author=options.author,
            message=options.message,
            environment=environment_from(options),
        )
        if result.info is not None and result.info.dirty and not options.allow_dirty:
            raise Error("Refusing to upload uncommitted changes (use '--allow-dirty')")

        files = []
        for name, path in [
            (options.name, result.vcl),
            *((asset.name, asset) for asset in result.assets),
        ]:
            files.append(vcli.put(name, path, result.description))
        return files


def command_upload(options: argparse.Namespace) -> None:
    upload(connect(options), options)


def command_deploy(options: argparse.Namespace) -> None:
    vcli = connect(options)
    group = vcli.find("vclgroup", options.group)
    if group is None:
        raise Error(f"VCLGroup {options.group!r} not found")

    # Never switch the main VCL of a VCLGroup (e.g., a typo in '--name' would
    # deploy the VCL of another environment). That's a manual change in
    # Varnish Controller. Only VCLGroups without a main VCL are initialized.
    main = group.get("mainVCL") or ""
    if main not in ("", "[empty]"):
        match = GROUP_MAIN_VCL_RE.fullmatch(main)
        if match is None:
            raise Error(f"Unexpected main VCL {main!r} in VCLGroup {options.group!r}")
        if match["name"] != options.name:
            raise Error(
                f"VCLGroup {options.group!r} uses {match['name']!r} as main VCL, "
                f"not {options.name!r}: change it manually in Varnish Controller "
                "if that's intended"
            )

    vcl, *includes = [
        (file["name"], f"{file['fileID']}:{file['version']}")
        for file in upload(vcli, options)
    ]
    logger.info(
        "Deploying %r (%s) to VCLGroup %r with includes: %s",
        *vcl,
        group["name"],
        ", ".join(f"{name!r} ({spec})" for name, spec in includes) or "-",
    )

    try:
        vcli(
            "vclgroup",
            "deploy",
            group["id"],
            vcl=vcl[1],
            includes=",".join(spec for _, spec in includes) or None,
            # Wait for all agents ('--percentage' isn't about where the VCL is
            # deployed, which is always every agent), so that the status check
            # below makes sense.
            wait=options.wait,
            percentage=100,
        )
    except Error as e:
        if "already deployed with specified files" not in str(e):
            raise
        logger.info("VCLGroup %r already running those versions", group["name"])

    # A successful exit code doesn't mean much: reaching '--wait' doesn't make
    # 'vclgroup deploy' fail, and some agents could be in error (e.g., unable
    # to load the VCL). Check the per-agent status of the last deployment.
    statuses = vcli("vclgroup", "deploy-status", group["id"]) or []
    for status in statuses:
        logger.info(
            "Agent %s: %s (%s, includes: %s)%s",
            status.get("agentID"),
            status.get("status"),
            status.get("mainVCL"),
            status.get("includes") or "-",
            f": {status['error']}" if status.get("error") else "",
        )
    if not statuses or any(status.get("status") != "success" for status in statuses):
        raise Error(
            f"Deployment of VCLGroup {group['name']!r} did not succeed on every "
            "agent (still in progress? try a longer '--wait')"
        )
    logger.info("VCLGroup %r deployed", group["name"])


###############################################################################
# MAIN
###############################################################################


def parse_env_value(value: str) -> str:
    """'--env-*' values, embedded as is in VCL string literals."""
    if not ENV_VALUE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"invalid value {value!r}")
    return value


def parse_root_vcl(value: str) -> Path:
    """Existing local file."""
    path = Path(value).resolve()
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"file {value!r} not found")
    return path


def parse_vcl_name(value: str) -> str:
    """VCL file name in Varnish Controller (no folders, '.vcl' suffix)."""
    if "/" in value or not value.endswith(".vcl") or value == ".vcl":
        raise argparse.ArgumentTypeError(
            f"invalid name {value!r}: expected something like 'pro.vcl'"
        )
    return value


def vcli_env(name: str) -> str | None:
    """Same variables 'vcli' reads by itself (empty means unset)."""
    return os.getenv(f"VARNISH_CONTROLLER_CLI_{name.upper()}") or None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build, upload and deploy VCL through Varnish Controller",
        epilog="The password can only be set through $VARNISH_CONTROLLER_CLI_PASSWORD.",
    )
    parser.add_argument(
        "--loglevel",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="logging level (default: %(default)s)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Options shared by all commands that build the VCL.
    vcl = argparse.ArgumentParser(add_help=False)
    vcl.add_argument(
        "file",
        metavar="ROOT_VCL",
        type=parse_root_vcl,
        help="root VCL file; includes are resolved relative to its folder",
    )
    vcl.add_argument(
        "--author",
        help="author for the VCL header and version descriptions "
        "(default: last commit)",
    )
    vcl.add_argument(
        "--message",
        help="message for the VCL header and version descriptions "
        "(default: last commit)",
    )
    for name, help in [
        ("id", "environment id, e.g., 'pro' (requires 'environment-<id>.vcl')"),
        ("dc", "environment data center, e.g., 'ES'"),
        ("az", "environment availability zone, e.g., 'A'"),
    ]:
        vcl.add_argument(
            f"--env-{name}", required=True, type=parse_env_value, help=help
        )

    # Options shared by all commands that talk to the Controller.
    controller = argparse.ArgumentParser(add_help=False)
    controller.add_argument(
        "--config",
        type=Path,
        default=vcli_env("config"),
        help="Varnish Controller CLI config file "
        "(default: $VARNISH_CONTROLLER_CLI_CONFIG, or '~/.vcli.yml')",
    )
    controller.add_argument(
        "--endpoint",
        default=vcli_env("endpoint"),
        required=vcli_env("endpoint") is None,
        help="API-GW endpoint, e.g., http://localhost:8002 "
        "(default: $VARNISH_CONTROLLER_CLI_ENDPOINT)",
    )
    controller.add_argument(
        "--organization",
        default=vcli_env("organization"),
        help="organization (default: $VARNISH_CONTROLLER_CLI_ORGANIZATION)",
    )
    controller.add_argument(
        "--username",
        default=vcli_env("username"),
        required=vcli_env("username") is None,
        help="username (default: $VARNISH_CONTROLLER_CLI_USERNAME)",
    )

    subparser = subparsers.add_parser(
        "build",
        parents=[vcl],
        help="build the files into a folder (automatic deployments from Git)",
        description=f"Write the joined VCL ('{BUILD_VCL}') and a copy of the non-VCL "
        "files next to the root VCL into a folder. Intended for automatic "
        "deployments from Git repositories: commit the output to the Git "
        "repository a VCLGroup is linked to, and Varnish Controller deploys it. "
        "Nothing is uploaded to Varnish Controller.",
    )
    subparser.set_defaults(handler=command_build)
    subparser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="output folder (created if needed, must be empty)",
    )

    # Options shared by all commands that upload files.
    upload = argparse.ArgumentParser(add_help=False)
    upload.add_argument(
        "--name",
        required=True,
        type=parse_vcl_name,
        help="name of the uploaded VCL file in Varnish Controller, e.g., 'pro.vcl'",
    )
    upload.add_argument(
        "--allow-dirty", action="store_true", help="allow uploading uncommitted changes"
    )

    subparser = subparsers.add_parser(
        "upload",
        parents=[vcl, controller, upload],
        help="build and upload the files (automatic deployments, tracking latest)",
        description="Build and upload the resulting files to Varnish Controller: "
        "the VCL named after '--name', any other file with its own name, as new "
        "versions if they already exist. Intended for traditional automatic "
        "deployments: a VCLGroup already using those files and tracking the "
        "latest versions deploys them by itself. Otherwise, nothing is deployed.",
    )
    subparser.set_defaults(handler=command_upload)

    subparser = subparsers.add_parser(
        "deploy",
        parents=[vcl, controller, upload],
        help="upload and deploy the files to a VCLGroup (manual deployments)",
        description="Run 'upload' and deploy the exact versions just uploaded to "
        "an existing VCLGroup: the VCL as the main VCL, any other file as an "
        "include. Intended for manual deployments. The VCLGroup must already "
        "use '--name' as main VCL (or have none). Fails unless the deployment "
        "succeeded on every agent.",
    )
    subparser.set_defaults(handler=command_deploy)
    subparser.add_argument("--group", required=True, help="VCLGroup name")
    subparser.add_argument(
        "--wait", default="60s", help="deployment timeout (default: %(default)s)"
    )

    return parser.parse_args()


def main() -> int:
    options = parse_args()
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(message)s",
        level=getattr(logging, options.loglevel),
    )

    try:
        options.handler(options)
    except Error as e:
        logger.error("%s", e)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception:
        logger.exception("Unexpected error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
