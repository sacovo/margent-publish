# Margent CLI

`margent push` uploads a folder to Margent: a built static site, or the sources
themselves. The server renders Markdown and table files (CSV, Parquet, Arrow, NDJSON,
Excel) into pages, so a repo of Markdown needs no build step. Run it from inside the content repo's git checkout.

```sh
pip install margent
```

`uv tool install margent` and `pipx install margent` work too. With uv you can also run it
without installing: `uvx margent push .`.

```sh
margent push dist         # a built site
margent push .            # Markdown/CSV sources
# from a checkout: uv run --project /path/to/margent/cli margent push .
```

Git-ignored files are left out, so pushing `.` doesn't upload `.venv/` or data your
`.gitignore` keeps private. A folder that is itself ignored (a typical `dist/`) is
uploaded whole. Git-ignored `.html` files that are left out get a warning: built pages in
a tracked staging folder usually mean the folder itself should be ignored.

What it needs:

- `.margent.yml` at the git root, listing the target projects
  (`projects: [prj_…]`, optional `secrets_allowlist`).
- An `origin` remote on GitHub (`git@github.com:owner/repo.git` or
  `https://github.com/owner/repo`): it is sent as the repo, and each project only
  accepts pushes from its linked repo.
- A push token: run `margent login` once (below), or set `MARGENT_TOKEN` to a personal
  API token with the `builds:push` scope (app: **Connect your agent** → **Push token for
  the CLI**), which wins over a saved one. The project must have *direct push* on, and you
  must be its owner or editor.
- `MARGENT_SERVER` (or `--server`): the app URL, e.g. `https://app.example.com`
  or `http://127.0.0.1:8000` in dev; without either, the one server `margent login` saved
  a token for. https is required except for 127.0.0.1, localhost and ::1. For token pushes
  the server is never taken from `.margent.yml` alone (a cloned repo must not decide where
  your token goes); if the yml names a different server, the push is refused.

The branch is the checked-out one (`--branch` overrides). In a clean checkout the commit
SHA is recorded; with uncommitted changes the build is marked "dirty".

After uploading, the CLI waits (up to 5 minutes) for the server's secret scan and
processing, then prints the projects that accepted the build, or the findings
(`file:line:rule (fingerprint)`; add the path glob or fingerprint to `secrets_allowlist`
for false positives). `--no-wait` returns right after the upload. Exit codes: `0`
accepted (possibly by no project; it says why to check), `1` rejected, still
processing, or not accepted by every project named with `--project`, `2` usage, git or
network errors.

Several projects in one repo (one per report, say): `--project prj_…` (repeatable) sends
only those projects in the uploaded yml, so the build goes to them alone. It only narrows:
a project the yml doesn't list is refused before anything is uploaded.

`--json` prints one JSON object on stdout when the server has answered: its answer
(`build`, `status`, `accepted`, and for token pushes `projects`), `http_status`, the
`exit` code, and `repo`, `branch`, `sha` (null when dirty) and `dirty`. Every other line
goes to stderr. With `--dry-run` it lists `files` instead. Usage, git and network errors
(exit code `2`) print no JSON.

Other options: `--dry-run` lists the files without uploading. `--oidc` authenticates with
the GitHub Actions OIDC token instead of `MARGENT_TOKEN` (used by `../action`; the
server may then come from the yml, since the token's audience binds it).

## margent login, margent logout

`margent login --server URL` gets a push token through the browser. It opens the
consent page (and prints its link), where you choose the projects and the expiry, and
waits for the page to hand the result back to a listener on `127.0.0.1`. The token is
saved in `~/.config/margent/credentials.json` (`$XDG_CONFIG_HOME`, mode 0600), one per
server, and `margent push` uses it when `MARGENT_TOKEN` is unset.

Over SSH, or with `--no-browser`, nothing listens: open the link anywhere you are signed
in, and paste the code the page shows into the terminal. Either way it is
an authorization code with PKCE: the code is worthless without the secret only this CLI
process holds, so a login link someone else sends you gives them nothing.

`margent login --agent [NAME]` gets a token for an MCP agent instead (shown as
"via NAME", default Claude Code). It isn't saved: with `claude` on PATH the CLI asks
before running `claude mcp add`, otherwise it prints the setup for each client.

`margent logout` revokes the saved token on the server and removes it from the file.

## margent check

`margent check [DIR]` tells you before a push which table files (CSV/TSV, Parquet, Arrow,
NDJSON, Excel) will be shown as tables and which will only be downloads, and whether the
upload would be refused (a file over the size limit, too many files). `push` runs the same
check and prints a warning for each problem; the push itself goes ahead.

The limits come from the server (`GET /api/limits`, no token sent, so the server may come
from `.margent.yml` here), falling back to built-in ones when it can't be reached. CSV and
NDJSON files are read the way the server reads them. Parquet and Arrow files get their
footer checked; with `pyarrow` installed also rows, columns and types. Excel workbooks get
their zip directory and first sheet's size checked. A binary file's unpacked size is only
known to the server. Exit code `1` when any file won't be a table or the upload would be
refused, so it can gate CI.

## Development

Tests: `uv run pytest`.

Releasing: in `cli/`, run `uv version --bump patch` (or `minor`), commit and push to
`main`, then tag that commit `cli-v<version>` and push the tag.
`.github/workflows/publish.yml` tests, builds and uploads to PyPI through trusted
publishing (no token stored). A version on PyPI can't be replaced, only followed by a new one.
