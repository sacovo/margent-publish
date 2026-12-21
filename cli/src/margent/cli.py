"""margent push [DIR] [--project PRJ]... [--server URL] [--branch B] [--dry-run] [--oidc] [--json]
margent check [DIR] [--server URL]
margent login [--server URL] [--agent [NAME]] [--no-browser]
margent logout [--server URL]

Token: MARGENT_TOKEN (a personal API token with the builds:push scope), else the one
`margent login` saved for the server, or --oidc inside GitHub Actions (needs
`permissions: id-token: write`).

Server: --server or MARGENT_SERVER, else the one server `margent login` saved a token
for. A token push never takes the server from the repo's .margent.yml alone (a cloned
repo must not decide where your token goes), and refuses if the yml names a different
one. OIDC pushes may use it: the token's audience is bound to that server.

--project narrows the upload to some of the projects .margent.yml lists: the yml sent with
the build lists only those, so a repo with several projects (one per report, say) can
publish each folder to its own. It can only narrow: a project the yml doesn't list is
refused here, and the server still checks the link, branch and rights of each.

--json prints one JSON object on stdout for scripts (the server's answer, the exit code,
the branch and commit) and moves every other line to stderr.

The server scans and publishes in the background; push polls GET /api/builds/<id>
(same credentials; a fresh OIDC token per poll) and prints the outcome, unless --no-wait.

check compares the folder with the server's limits (GET /api/limits, public: no token
is sent, so the server may come from the yml too): which files will be tables, and
whether the upload would be refused. push runs the same check and warns.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

from . import check as checker
from . import gitinfo, limits, login, net
from .archive import ArchiveError, build_archive, collect, ignored_html

CONFIG_NAME = ".margent.yml"
TIMEOUT = 300
POLL_INTERVAL = 2
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class CLIError(Exception):
    pass


def check_server(url: str) -> str:
    """Return the normalized server URL; https, or http only to a loopback host. No credentials."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        host, _ = parts.hostname, parts.port  # .port raises on a malformed port
    except ValueError as exc:
        raise CLIError(f"Invalid server URL: {url!r}") from exc
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise CLIError("The server URL must not contain credentials.")
    if parts.query or parts.fragment or not host:
        raise CLIError(f"Invalid server URL: {url!r}")
    if not (parts.scheme == "https" or (parts.scheme == "http" and host in LOOPBACK)):
        raise CLIError("The server URL must use https (http only for 127.0.0.1, localhost or ::1).")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def resolve_server(args, config: dict, env=os.environ) -> str:
    configured = args.server or env.get("MARGENT_SERVER")
    repo_server = config.get("server") or ""
    if not isinstance(repo_server, str):  # never str() it: YAML aliases can expand to gigabytes
        raise CLIError(f"`server` in {CONFIG_NAME} must be a URL.")
    if args.oidc or args.dry_run:
        url = configured or repo_server
        if not url:
            raise CLIError(f"No server: pass --server, set MARGENT_SERVER or `server:` in {CONFIG_NAME}.")
        return check_server(url)
    configured = configured or login.only_server(env)
    if not configured:
        raise CLIError(
            "No server: pass --server, set MARGENT_SERVER or run margent login. For token pushes the server is not"
            f" taken from {CONFIG_NAME} (the repo must not choose where your token is sent)."
        )
    server = check_server(configured)
    if repo_server and check_server(repo_server) != server:
        raise CLIError(
            f"{CONFIG_NAME} names server {check_server(repo_server)} but you configured {server}."
            " Refusing to push; fix the yml or your --server / MARGENT_SERVER."
        )
    return server


def oidc_token(server: str, env=os.environ) -> str:
    """Request a GitHub Actions OIDC token whose audience is `<server>/ingest`."""
    url, bearer = env.get("ACTIONS_ID_TOKEN_REQUEST_URL"), env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not bearer:
        raise CLIError("No OIDC environment. Run in GitHub Actions with `permissions: id-token: write`.")
    sep = "&" if "?" in url else "?"
    audience = urllib.parse.quote(f"{server}/ingest", safe="")
    req = urllib.request.Request(  # noqa: S310
        f"{url}{sep}audience={audience}", headers={"Authorization": f"Bearer {bearer}"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 -- URL from the Actions runner
        return json.load(resp)["value"]


def _call(url: str, token: str, body: bytes | None = None, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(  # noqa: S310 -- scheme checked by check_server
        url, data=body, method="POST" if body is not None else "GET", headers={"Authorization": f"Bearer {token}"}
    )
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with net.opener.open(req, timeout=TIMEOUT) as resp:  # scheme checked by check_server
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.load(exc)
        except ValueError:
            return exc.code, {"error": exc.reason}


def upload(server: str, token: str, body: bytes, headers: dict) -> tuple[int, dict]:
    return _call(f"{check_server(server)}/api/ingest", token, body, {"Content-Type": "application/gzip", **headers})


def wait(server: str, get_token, build: str, timeout: float = TIMEOUT, interval: float = POLL_INTERVAL):
    """Poll GET /api/builds/<id> until the server-side scan and processing are done."""
    deadline = time.monotonic() + timeout
    while True:
        status, data = _call(f"{check_server(server)}/api/builds/{urllib.parse.quote(build)}", get_token())
        if status != 200 or data.get("status") != "processing" or time.monotonic() >= deadline:
            return status, data
        time.sleep(interval)


def report(status: int, data: dict, out=None, wanted: list[str] | None = None) -> int:
    out = out or sys.stdout
    if data.get("status") == "processing":
        print(
            f"Build {data.get('build')} is still processing (secret scan, publishing); check the project page.",
            file=out,
        )
        return 1
    if status >= 400 or data.get("status") == "rejected":
        print(f"Upload rejected{f' ({status})' if status >= 400 else ''}: {data.get('error', 'error')}", file=out)
        for finding in data.get("findings", []):
            print(f"  {finding}", file=out)
        if data.get("findings"):
            print("False positive? Add the path or the fingerprint to secrets_allowlist in .margent.yml.", file=out)
        return 1
    accepted = data.get("accepted", 0)
    # No build ID when the server refused before creating one (no project could accept it).
    what = f"Build {data['build']}" if data.get("build") else "Upload"
    print(f"{what}: accepted by {accepted} project(s).", file=out)
    for project in data.get("projects", []):
        print(f"  {project}", file=out)
    if not accepted:
        print(
            "No project accepted it. Check: listed in .margent.yml, repo linked, branch configured"
            " (and for direct pushes: allow_direct_push, owner/editor role, token project allowlist).",
            file=out,
        )
    if wanted:
        # Named projects are a promise: a scheduled build must fail when one of them didn't take it.
        # OIDC answers carry no project names (public Actions logs), only the count.
        took = data.get("projects")
        missing = [p for p in wanted if p not in took] if took is not None else []
        if missing or (took is None and accepted < len(set(wanted))):
            which = ", ".join(missing) or f"{accepted} of {len(set(wanted))} took it"
            print(f"Not accepted by every project named with --project: {which}.", file=out)
            return 1
    return 0


def narrow_projects(config: dict, wanted: list[str]) -> str:
    """The yml to upload when --project names some of the listed projects."""
    listed = config.get("projects") or []
    if not isinstance(listed, list):
        raise CLIError(f"`projects` in {CONFIG_NAME} must be a list.")
    unlisted = [p for p in wanted if p not in listed]
    if unlisted:
        raise CLIError(f"{', '.join(unlisted)} not listed in {CONFIG_NAME}; --project only narrows that list.")
    return yaml.safe_dump({**config, "projects": list(dict.fromkeys(wanted))}, sort_keys=False)


def _synthesize_config(projects: list[str]) -> tuple[str, dict]:
    unique = list(dict.fromkeys(projects))
    return yaml.safe_dump({"projects": unique}, sort_keys=False), {"projects": unique}


def _check_target(target: Path, paths: list[str], limit_set) -> list:
    if target.is_file():
        return checker.problems(checker.check(target.parent, paths, limit_set))
    return checker.problems(checker.check(target, paths, limit_set))


def push(args) -> int:
    out = sys.stderr if args.json else sys.stdout  # with --json, stdout carries the JSON alone
    target = Path(args.dir)
    if not target.exists() or not (target.is_dir() or target.is_file()):
        raise CLIError(f"{target} does not exist.")
    info = gitinfo.detect(Path.cwd())
    config_path = info.root / CONFIG_NAME
    if config_path.is_file():
        config_text = config_path.read_text()
        config = yaml.safe_load(config_text) or {}
        if not isinstance(config, dict):
            raise CLIError(f"{CONFIG_NAME} must be a mapping (key: value).")
        if args.project:
            config_text = narrow_projects(config, args.project)
    elif args.project and not args.oidc:
        config_text, config = _synthesize_config(args.project)
    else:
        raise CLIError(f"No {CONFIG_NAME} at the git root ({info.root}); pass --project PRJ for direct push.")
    server = resolve_server(args, config)
    branch = args.branch or info.branch or "main"
    # A source folder (PLAN §2.8) uploads without what .gitignore keeps out of the repo.
    ignored = gitinfo.ignored(target) if target.is_dir() else set()
    body, paths = build_archive(target, config_text, ignored)
    if target.is_dir() and (skipped := ignored_html(target, ignored)):
        # Built pages under a tracked folder are usually git-ignored output, and dropping them
        # silently looks like a rendering problem on the server.
        shown = ", ".join(skipped[:5]) + (f" and {len(skipped) - 5} more" if len(skipped) > 5 else "")
        folder = target.as_posix().rstrip("/")
        example = f" (`{folder}/` in .gitignore)" if folder not in ("", ".") else ""
        print(
            f"Warning: {len(skipped)} git-ignored HTML file(s) left out: {shown}. "
            f"To upload a build folder whole, git-ignore the folder itself{example}.",
            file=sys.stderr,
        )
    headers = {"X-Margent-Branch": branch, "X-Margent-Repo": info.repo}
    if info.sha and not info.dirty:
        headers["X-Margent-Sha"] = info.sha
    else:
        headers["X-Margent-Dirty"] = "1"
    state = "dirty" if info.dirty else info.sha[:12]
    print(f"{len(paths)} files, {len(body)} bytes; {info.repo or '?'} {branch or '?'} ({state}) -> {server}", file=out)
    limit_set, source = limits.fetch(server)
    for r in _check_target(target, paths, limit_set):
        print(f"Warning: {r.path}: {r.message} (margent check {args.dir} for details).", file=sys.stderr)
    local = {"repo": info.repo, "branch": branch, "sha": info.sha if not info.dirty else None, "dirty": info.dirty}
    if args.dry_run:
        if args.json:
            print(json.dumps({"dry_run": True, "files": paths, **local}))
        else:
            for p in paths:
                print(f"  {p}")
        return 0
    if args.oidc:
        token = oidc_token(server)
    else:
        token = os.environ.get("MARGENT_TOKEN", "") or login.stored_token(server)
        if not token:
            raise CLIError(f"Run margent login --server {server}, or set MARGENT_TOKEN to a token with builds:push.")
        if not branch:
            raise CLIError("Could not detect the branch; pass --branch.")
    status, data = upload(server, token, body, headers)
    if status == 202 and data.get("status") == "processing" and not args.no_wait:
        print(f"Uploaded build {data.get('build')}; waiting for the server's secret scan...", file=out)
        status, data = wait(server, (lambda: oidc_token(server)) if args.oidc else (lambda: token), data["build"])
    code = report(status, data, out=out, wanted=args.project)
    if args.json:
        print(json.dumps({**data, "http_status": status, "exit": code, **local}))
    return code


def share(args) -> int:
    """Create a direct-push project in --org and publish a file or directory straight to it."""
    out = sys.stderr if args.json else sys.stdout
    target = Path(args.path)
    if not target.exists() or not (target.is_dir() or target.is_file()):
        raise CLIError(f"{target} does not exist.")
    server = login_server(args)
    token = os.environ.get("MARGENT_TOKEN", "") or login.stored_token(server)
    if not token:
        raise CLIError(f"Run margent login --server {server}, or set MARGENT_TOKEN to a token with projects:create.")
    name = (args.name or target.stem.replace("-", " ").replace("_", " ").strip() or target.name)[:120]
    payload: dict[str, str] = {"name": name}
    if args.slug:
        payload["slug"] = args.slug
    api_url = f"{server}/api/orgs/{urllib.parse.quote(args.org, safe='')}/projects"
    c_status, created = _call(
        api_url,
        token,
        json.dumps(payload).encode(),
        {"Content-Type": "application/json"},
    )
    if c_status >= 400 or "project_id" not in created:
        raise CLIError(f"Could not create project ({c_status}): {created.get('error', 'error')}")
    project_id = created["project_id"]
    url = created.get("url", "")
    config_text, _ = _synthesize_config([project_id])
    ignored = gitinfo.ignored(target) if target.is_dir() else set()
    body, paths = build_archive(target, config_text, ignored)
    headers = {"X-Margent-Branch": "main", "X-Margent-Repo": "", "X-Margent-Dirty": "1"}
    print(f"Created {created.get('name', name)} ({project_id}); uploading {len(paths)} file(s)...", file=out)
    status, data = upload(server, token, body, headers)
    if status == 202 and data.get("status") == "processing" and not args.no_wait:
        status, data = wait(server, lambda: token, data["build"])
    code = report(status, data, out=out, wanted=[project_id])
    if code == 0 and url:
        print(f"Live at: {url}", file=out)
    if args.json:
        print(json.dumps({**data, "project_id": project_id, "url": url, "http_status": status, "exit": code}))
    return code


def check(args) -> int:
    build_dir = Path(args.dir)
    if not build_dir.is_dir():
        raise CLIError(f"{build_dir} is not a directory.")
    server, ignored = args.server or os.environ.get("MARGENT_SERVER"), set()
    try:
        info = gitinfo.detect(Path.cwd())
        ignored = gitinfo.ignored(build_dir)
        config_path = info.root / CONFIG_NAME
        config = yaml.safe_load(config_path.read_text()) if config_path.is_file() else {}
        repo_server = config.get("server") if isinstance(config, dict) else None
        server = server or (repo_server if isinstance(repo_server, str) else None)
    except (subprocess.CalledProcessError, OSError, yaml.YAMLError):  # not a git checkout: the folder as it is
        ignored = set()
    paths = collect(build_dir, ignored)
    limit_set, source = limits.fetch(check_server(server) if server else None)
    return checker.report(checker.check(build_dir, paths, limit_set), source, sys.stdout)


def login_server(args, env=os.environ) -> str:
    """Where a token is requested or revoked: never from the repo's yml."""
    url = args.server or env.get("MARGENT_SERVER") or login.only_server(env)
    if not url:
        raise CLIError("No server: pass --server or set MARGENT_SERVER.")
    return check_server(url)


def do_login(args) -> int:
    server = login_server(args)
    kind = login.AGENT if args.agent is not None else login.PUSH
    data = login.get_code(server, kind=kind, label=args.agent or "", paste=login.wants_paste(args.no_browser))
    if not isinstance(data.get("token"), str):
        raise CLIError("The server's answer has no token.")
    if data.get("kind") == login.AGENT:
        login.finish_agent(data)
    else:
        login.finish_push(server, data)
    return 0


def do_logout(args) -> int:
    server = login_server(args)
    token = login.stored_token(server)
    if not token:
        print(f"No saved token for {server}.")
        return 0
    revoked = login.revoke(server, token)
    login.forget(server)
    print(f"{'Revoked' if revoked else 'Removed (it was already revoked or expired)'} the saved token for {server}.")
    if os.environ.get("MARGENT_TOKEN"):
        print("MARGENT_TOKEN is still set in this shell; logout doesn't touch it.")
    return 0


def template_push(args) -> int:
    """Push an org template folder (template.yml + optional theme.css, starter.md, GUIDE.md, assets/)."""
    import base64

    out = sys.stderr if args.json else sys.stdout
    root = Path(args.dir)
    if not root.is_dir():
        raise CLIError(f"{root} is not a directory.")
    meta_path = root / "template.yml"
    if not meta_path.is_file():
        raise CLIError(f"No template.yml found in {root}.")
    meta = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
    if not isinstance(meta, dict):
        raise CLIError("template.yml must be a mapping with slug, name, and kind.")
    slug = str(meta.get("slug") or "").strip()
    name = str(meta.get("name") or "").strip()
    kind = str(meta.get("kind") or "marp").strip()
    if not slug or not name:
        raise CLIError("template.yml must set `slug` and `name`.")

    css = ""
    for candidate in ("theme.css", "style.css"):
        p = root / candidate
        if p.is_file() and not p.is_symlink():
            css = p.read_text(encoding="utf-8")
            break
    starter_path = root / "starter.md"
    starter_md = (
        starter_path.read_text(encoding="utf-8") if starter_path.is_file() and not starter_path.is_symlink() else ""
    )
    guide_path = root / "GUIDE.md"
    guide = guide_path.read_text(encoding="utf-8") if guide_path.is_file() and not guide_path.is_symlink() else ""

    assets: list[dict[str, str]] = []
    assets_dir = root / "assets"
    if assets_dir.exists():
        if assets_dir.is_symlink() or not assets_dir.is_dir():
            raise CLIError("assets must be a regular directory (not a symlink).")
        for entry in sorted(assets_dir.iterdir()):
            if entry.is_symlink():
                raise ArchiveError(f"Symlinks are not supported in assets/: {entry.name}")
            if not entry.is_file():
                continue
            data = entry.read_bytes()
            if len(data) > 1024 * 1024:
                raise CLIError(f"Asset {entry.name} exceeds 1 MB.")
            assets.append({"filename": entry.name, "content_b64": base64.b64encode(data).decode("ascii")})

    server = login_server(args)
    token = os.environ.get("MARGENT_TOKEN", "") or login.stored_token(server)
    if not token:
        raise CLIError(f"Run margent login --server {server}, or set MARGENT_TOKEN to an admin token.")
    payload = {
        "slug": slug,
        "name": name,
        "kind": kind,
        "css": css,
        "starter_md": starter_md,
        "guide": guide,
        "assets": assets,
    }
    url = f"{server}/api/orgs/{urllib.parse.quote(args.org, safe='')}/templates"
    status, data = _call(url, token, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"})
    if status >= 400:
        print(f"Template push failed ({status}): {data.get('error', 'error')}", file=out)
        if args.json:
            print(json.dumps({**data, "http_status": status, "exit": 1}))
        return 1
    action = "Created" if data.get("created") else "Updated"
    print(
        f"{action} template {data.get('slug', slug)} in {args.org} ({len(data.get('assets', []))} asset(s)).", file=out
    )
    if args.json:
        print(json.dumps({**data, "http_status": status, "exit": 0}))
    return 0


def template_cmd(args) -> int:
    if args.template_command == "push":
        return template_push(args)
    raise CLIError(f"Unknown template command: {args.template_command}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="margent")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("push", help="Upload a built directory or single file.")
    p.add_argument("dir", nargs="?", default="dist", help="Build output directory or file (default: dist).")
    p.add_argument(
        "--project",
        action="append",
        metavar="PRJ",
        help="Publish only to this project of the yml's list (repeatable; default: all listed).",
    )
    p.add_argument(
        "--json", action="store_true", help="Print the outcome as one JSON object on stdout; the rest on stderr."
    )
    p.add_argument("--server", help="Server URL (default: MARGENT_SERVER; with --oidc also `server:` in the yml).")
    p.add_argument("--branch", help="Branch to publish as (default: current branch; ignored with --oidc).")
    p.add_argument("--dry-run", action="store_true", help="Build the archive and list files; don't upload.")
    p.add_argument("--no-wait", action="store_true", help="Don't wait for the server's scan and publish.")
    p.add_argument("--oidc", action="store_true", help="Authenticate with the GitHub Actions OIDC token.")
    c = sub.add_parser("check", help="Check which files will be tables, and that the upload fits the limits.")
    c.add_argument("dir", nargs="?", default="dist", help="Folder to check (default: dist).")
    c.add_argument("--server", help="Server whose limits to use (default: MARGENT_SERVER, then the yml's).")
    li = sub.add_parser("login", help="Get a token through the browser.")
    li.add_argument("--server", help="Server URL (default: MARGENT_SERVER).")
    li.add_argument(
        "--agent",
        nargs="?",
        const="Claude Code",
        metavar="NAME",
        help="A token for an MCP agent, shown as “via NAME” (default: Claude Code), instead of a push token.",
    )
    li.add_argument("--no-browser", action="store_true", help="Don't open a browser; paste the code it shows.")
    lo = sub.add_parser("logout", help="Revoke and forget the saved push token.")
    lo.add_argument("--server", help="Server URL (default: MARGENT_SERVER, or the only saved one).")
    sh = sub.add_parser("share", help="Create a project in an organization and publish a file or directory to it.")
    sh.add_argument("path", help="File or directory to share.")
    sh.add_argument("--org", required=True, help="Organization slug.")
    sh.add_argument("--name", help="Project name (default: derived from path).")
    sh.add_argument("--slug", help="Optional project URL slug.")
    sh.add_argument("--server", help="Server URL (default: MARGENT_SERVER or saved login).")
    sh.add_argument("--no-wait", action="store_true", help="Don't wait for the server's scan and publish.")
    sh.add_argument("--json", action="store_true", help="Print the outcome as one JSON object on stdout.")
    tpl = sub.add_parser("template", help="Manage organization templates.")
    tpl_sub = tpl.add_subparsers(dest="template_command", required=True)
    tp = tpl_sub.add_parser("push", help="Create or update an organization template from a directory.")
    tp.add_argument("dir", nargs="?", default=".", help="Template directory containing template.yml (default: .).")
    tp.add_argument("--org", required=True, help="Organization slug.")
    tp.add_argument("--server", help="Server URL (default: MARGENT_SERVER or saved login).")
    tp.add_argument("--json", action="store_true", help="Print the outcome as one JSON object on stdout.")
    args = parser.parse_args(argv)
    commands = {
        "check": check,
        "push": push,
        "share": share,
        "template": template_cmd,
        "login": do_login,
        "logout": do_logout,
    }
    try:
        return commands[args.command](args)
    except (CLIError, ArchiveError, login.LoginError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # git/network failures: short message, no traceback
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
