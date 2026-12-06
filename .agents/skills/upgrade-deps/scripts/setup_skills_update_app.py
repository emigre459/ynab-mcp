#!/usr/bin/env python3
"""Create the repo owner's GitHub App for the nightly skills update, in two clicks.

The nightly ``skills update`` workflow needs an App (``SKILLS_UPDATE_APP_CLIENT_ID`` +
``SKILLS_UPDATE_APP_PRIVATE_KEY``) or a PAT (``SKILLS_UPDATE_TOKEN``) and fails
without one. This script sets up the App through GitHub's manifest flow ("Registering
a GitHub App from a manifest"):

0. create the ``skills-update`` deployment environment, limited to the default
   branch, and check that the default branch's ``skills-update.yml`` runs in it
   (before any click, so a refusal costs nothing on GitHub);
1. build a private, webhook-less manifest asking only for ``contents`` and
   ``pull_requests`` write;
2. open an auto-submitting form that posts it to GitHub; **the person clicks
   Create**;
3. take GitHub's redirect on a one-shot ``127.0.0.1`` listener (or a pasted URL with
   ``--no-browser``), checking ``state``;
4. trade the code for the App's id, client id, slug and private key
   (``gh api -X POST /app-manifests/<code>/conversions``);
5. store the client id and key as secrets of that environment, the key on ``gh``'s
   stdin only, and list any copies still at repo or org level (with the commands to
   remove them: they keep the gap open, and nothing is deleted for you);
6. open the App's install page; **the person clicks Install**;
7. add ``<slug>[bot]`` to ``.github/skills-update-lane.json`` so the review gate's
   skills-update lane accepts the App's PRs.

``--existing-app SLUG`` is for another repo of an org whose App and org secrets
already exist (made once with ``--org-secrets``): it adds the repo to both org
secrets' selected repositories, never replacing their lists, then runs steps 6 and 7.
A personal repo has no org secrets to share, so it needs its own App (or a PAT). A
private App installs only on the account that owns it, so an org-owned repo needs
``--org <org>``, and a personal repo's App can only be created by its owner.
``--org-secrets`` refuses to overwrite an org secret that already exists: it belongs
to an existing App.

Why the environment: anyone with write access can run a modified copy of the
workflow from their own branch. A repo or org secret reaches that run, so it could
mint the bot's token and push as the bot. An environment secret reaches only runs on
the default branch. Org secrets can't be limited that way, so ``--org-secrets`` and
``--existing-app`` leave that gap open (the summary says so). If GitHub refuses to
create the environment, the script stops with GitHub's error: it never falls back to
repo secrets (a live test showed a GitHub Free private repo gets the environment).

The install confirmation is read from stdin; at end of input (an agent's background
run) the summary says the install was not confirmed and how to check it.

The private key never lands in argv, on disk, in output, or in an error message. Run
it with ``python3`` (stdlib only) from anywhere inside the repo's git checkout: the
lane file goes at the work tree's root. ``gh`` must be logged in with admin on the
repo. ``GH_CMD`` overrides the ``gh`` executable (the test seam). Exit
0 on success, 1 on any refusal or failure, with the reason on stderr.
"""

from __future__ import annotations

import argparse
import base64
import hmac
import html
import http.server
import json
import os
import re
import secrets
import socket
import subprocess  # nosec B404 -- fixed gh argv, no shell
import sys
import tempfile
import time
import urllib.parse
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

DEFAULT_PERMISSIONS = {"contents": "write", "pull_requests": "write"}
LANE_FILE = Path(".github") / "skills-update-lane.json"
LANE_BRANCH = "skills-update"
# The names (never the values) of the skills-update secrets. CodeQL's clear-text
# logging query reads "secret" or "key" in an identifier as sensitive data, and these
# names are printed in instructions, so the identifiers avoid those words.
CLIENT_ID_VAR = "SKILLS_UPDATE_APP_CLIENT_ID"
APP_PEM_VAR = "SKILLS_UPDATE_APP_PRIVATE_KEY"
PAT_VAR = "SKILLS_UPDATE_TOKEN"
SKILLS_UPDATE_VARS = (CLIENT_ID_VAR, APP_PEM_VAR, PAT_VAR)
# The deployment environment that holds the secrets. Its branch policy allows only
# the default branch, so a workflow run from any other branch gets no token.
ENVIRONMENT = "skills-update"
WORKFLOW_PATH = ".github/workflows/skills-update.yml"
# Printed once, under the removal commands from move_steps, never as one of them.
LEFTOVER_WARNING = (
    "Until these are gone, a workflow on any branch can still read those copies "
    "and mint the bot's token."
)
# The workflow's job that must run in the environment.
WORKFLOW_JOB = "skills-update"
_KEY_RE = re.compile(r"^(?P<indent>[ ]*)(?P<key>[A-Za-z0-9_-]+):[ ]*(?P<value>.*)$")
_NAME_VALUE_RE = re.compile(r"^([\"']?)skills-update\1[ ]*(?:#.*)?$")
# The flow form, `environment: {name: skills-update, deployment: false}`.
_FLOW_NAME_RE = re.compile(
    r"^\{(?:.*,)?[ ]*name:[ ]*([\"']?)skills-update\1[ ]*(?:,.*)?\}[ ]*(?:#.*)?$"
)
CALLBACK_PATH = "/callback"
# How long the listener waits for the person to review the page and click Create
# before falling back to a pasted redirect URL.
LISTEN_TIMEOUT = 600.0

_CODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_./-]*$")
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [^-]+-----.*?(?:-----END [^-]+-----|\Z)", re.DOTALL
)
_CLOSE_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Skills update App</title>"
    "<p>GitHub sent the App back to the setup script. You can close this tab.</p>"
)
_REFUSED_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Skills update App</title>"
    "<p>The setup script refused this redirect. See the terminal.</p>"
)


class SetupError(SystemExit):
    """A refusal or failure the script reports and exits 1 on.

    It is a ``SystemExit`` so a helper used on its own still ends the process with
    the message; ``main`` catches it and returns 1. Messages never hold the key.
    """


class AppCredentials(NamedTuple):
    """What the manifest conversion returns that the setup keeps.

    Attributes
    ----------
    app_id : int
        The App's numeric id (shown in the summary only).
    client_id : str
        The App's Client ID, like ``Iv23li...`` (``SKILLS_UPDATE_APP_CLIENT_ID``).
    slug : str
        The App's URL slug; its bot login is ``<slug>[bot]``.
    pem : str
        The App's private key. Never printed: ``repr`` hides it.
    """

    app_id: int
    client_id: str
    slug: str
    pem: str

    def __repr__(self) -> str:
        """Show the id and slug, never the key."""
        return (
            f"AppCredentials(app_id={self.app_id!r}, client_id={self.client_id!r}, "
            f"slug={self.slug!r}, pem=<hidden>)"
        )


def _gh_cmd() -> str:
    return os.environ.get("GH_CMD") or "gh"


def _redact(text: str, secret: str | None) -> str:
    """Strip any PEM block, and every line of ``secret``, out of ``text``."""
    text = _PEM_BLOCK_RE.sub("[redacted key]", text)
    if secret:
        for line in secret.splitlines():
            line = line.strip()
            if line and not line.startswith("-----"):
                text = text.replace(line, "[redacted]")
    return text


def _gh_proc(
    args: Sequence[str], stdin_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``gh`` and return the finished process, whatever its exit code.

    Parameters
    ----------
    args : Sequence[str]
        The ``gh`` arguments. They must never hold a secret.
    stdin_text : str | None
        Text for ``gh``'s stdin (the only way a secret reaches it).

    Returns
    -------
    subprocess.CompletedProcess[str]
        The finished ``gh``, its output captured.

    Raises
    ------
    SetupError
        ``gh`` is missing.
    """
    try:
        return subprocess.run(  # nosec B603 -- fixed gh argv, no shell
            [_gh_cmd(), *args],
            input=stdin_text,
            stdin=None if stdin_text is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise SetupError(
            "gh is not installed or not on PATH: https://cli.github.com"
        ) from None


def _gh(
    args: Sequence[str], *, stdin_text: str | None = None, secret: str | None = None
) -> str:
    """Run ``gh`` and return its stdout, or raise ``SetupError``.

    Parameters
    ----------
    args : Sequence[str]
        The ``gh`` arguments. They must never hold a secret.
    stdin_text : str | None
        Text for ``gh``'s stdin (the only way a secret reaches it).
    secret : str | None
        A value scrubbed out of the error message if ``gh`` echoes it.

    Returns
    -------
    str
        ``gh``'s stdout.

    Raises
    ------
    SetupError
        ``gh`` is missing or exits non-zero. The message holds the command and
        ``gh``'s redacted stderr, never its stdout.
    """
    proc = _gh_proc(args, stdin_text)
    if proc.returncode != 0:
        _fail(args, proc, secret)
    return proc.stdout


def _fail(
    args: Sequence[str],
    proc: subprocess.CompletedProcess[str],
    secret: str | None = None,
) -> NoReturn:
    """Raise ``SetupError`` for a failed ``gh`` call, with its redacted stderr."""
    detail = _redact(proc.stderr.strip(), secret)
    raise SetupError(f"`gh {' '.join(args)}` failed (exit {proc.returncode}): {detail}")


def _is_not_found(proc: subprocess.CompletedProcess[str]) -> bool:
    """Whether a failed ``gh api`` call was GitHub's 404."""
    return proc.returncode != 0 and "HTTP 404" in proc.stderr


def build_manifest(
    repo: str, redirect_url: str, name: str | None = None
) -> dict[str, Any]:
    """Build the App manifest: private, no webhook, two write permissions.

    Parameters
    ----------
    repo : str
        ``owner/name`` of the repo the App serves.
    redirect_url : str
        Where GitHub sends the browser, with ``?code=…&state=…``, after Create.
    name : str | None
        The App's name; defaults to ``<repo-name>-skills-update``. The person can
        edit it on GitHub's page (names are unique across GitHub).

    Returns
    -------
    dict[str, Any]
        The manifest to post as JSON.
    """
    repo_url = f"https://github.com/{repo}"
    return {
        "name": name or f"{repo.split('/')[1]}-skills-update",
        "url": repo_url,
        "hook_attributes": {"url": repo_url, "active": False},
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(DEFAULT_PERMISSIONS),
        "default_events": [],
    }


def registration_url(org: str | None) -> str:
    """Return the page that registers an App from a manifest, for a user or an org."""
    if org:
        return f"https://github.com/organizations/{org}/settings/apps/new"
    return "https://github.com/settings/apps/new"


def form_html(action: str, manifest: Mapping[str, Any], state: str) -> str:
    """Return a page that posts ``manifest`` and ``state`` to ``action`` on load.

    Parameters
    ----------
    action : str
        The registration URL, with ``?state=<state>`` appended.
    manifest : Mapping[str, Any]
        The App manifest; sent as JSON in the hidden ``manifest`` field.
    state : str
        The anti-forgery value GitHub echoes back on the redirect.

    Returns
    -------
    str
        A self-contained HTML page; a visible button covers a blocked auto-submit.
    """
    value = html.escape(json.dumps(manifest), quote=True)
    return (
        "<!doctype html>\n<html><head><meta charset=utf-8>"
        "<title>Create the skills update App</title></head>\n"
        '<body onload="document.forms[0].submit()">\n'
        f'<form method="post" action="{html.escape(action, quote=True)}">\n'
        f'<input type="hidden" name="manifest" value="{value}">\n'
        f'<input type="hidden" name="state" value="{html.escape(state, quote=True)}">\n'
        "<p>Sending you to GitHub to create the App...</p>\n"
        '<button type="submit">Continue to GitHub</button>\n'
        "</form>\n</body></html>\n"
    )


def parse_callback(text: str, expected_state: str, *, allow_bare: bool = False) -> str:
    """Return the manifest code from GitHub's redirect, checking ``state``.

    Parameters
    ----------
    text : str
        A full redirect URL, a path such as ``/callback?code=X&state=S``, or (with
        ``allow_bare``) the bare code.
    expected_state : str
        The ``state`` this run sent; a redirect carrying any other is refused.
    allow_bare : bool
        Accept a bare code, skipping the state check. Only for a code the person
        pasted themselves; the listener never allows it.

    Returns
    -------
    str
        The code to convert.

    Raises
    ------
    ValueError
        The state is missing or wrong, or there is no well-formed code.
    """
    text = text.strip()
    if "?" in text or "=" in text:
        query = urllib.parse.urlsplit(text).query if "?" in text else text
        params = urllib.parse.parse_qs(query)
        code = params.get("code", [""])[0]
        state = params.get("state", [""])[0]
        if not code:
            raise ValueError("the redirect carries no code")
        if not _CODE_RE.match(code):
            raise ValueError("the redirect's code is malformed")
        if not state or not hmac.compare_digest(
            state.encode(), expected_state.encode()
        ):
            raise ValueError("the redirect's state doesn't match this run; refused")
        return code
    if not text:
        raise ValueError("no code was given")
    if not allow_bare:
        raise ValueError("expected a redirect URL with code and state")
    if not _CODE_RE.match(text):
        raise ValueError("that code is malformed")
    return text


def wait_for_callback(
    port: int,
    expected_state: str,
    timeout: float,
    *,
    ready: Callable[[int], None] | None = None,
) -> str:
    """Serve one GitHub redirect on ``127.0.0.1`` and return its code.

    Parameters
    ----------
    port : int
        Port to bind; 0 picks a free one.
    expected_state : str
        The ``state`` this run sent.
    timeout : float
        Seconds to wait for the redirect.
    ready : Callable[[int], None] | None
        Called with the bound port once the listener accepts connections, before
        waiting (the caller builds the redirect URL and opens the browser here).

    Returns
    -------
    str
        The code from the redirect.

    Raises
    ------
    ValueError
        The redirect's state or code is refused (see ``parse_callback``).
    TimeoutError
        No redirect arrived in time.
    """
    outcome: dict[str, Any] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if urllib.parse.urlsplit(self.path).path != CALLBACK_PATH:
                self.send_error(404)
                return
            try:
                outcome["code"] = parse_callback(self.path, expected_state)
            except ValueError as exc:
                outcome["error"] = exc
                self._reply(400, _REFUSED_PAGE)
                return
            self._reply(200, _CLOSE_PAGE)

        def _reply(self, status: int, page: str) -> None:
            body = page.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            """Stay quiet: the request line carries the one-time code."""

    with http.server.HTTPServer(("127.0.0.1", port), Handler) as server:
        if ready is not None:
            ready(server.server_address[1])
        deadline = time.monotonic() + timeout
        while not outcome:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("no redirect from GitHub arrived in time")
            server.timeout = remaining
            server.handle_request()
    if "error" in outcome:
        raise outcome["error"]
    return str(outcome["code"])


def convert_manifest(code: str) -> AppCredentials:
    """Trade the manifest code for the new App's id, slug and private key.

    Parameters
    ----------
    code : str
        The code from GitHub's redirect (valid for one hour, once).

    Returns
    -------
    AppCredentials
        The id, slug and key. The rest of the response (client secret etc.) is
        dropped.

    Raises
    ------
    SetupError
        The code is malformed, ``gh`` fails, or the response lacks a field. The
        response itself is never echoed.
    """
    if not _CODE_RE.match(code):
        raise SetupError("the manifest code is malformed")
    out = _gh(["api", "-X", "POST", f"/app-manifests/{code}/conversions"])
    bad = SetupError(
        "GitHub's manifest conversion response was missing the App's id, client id, "
        "slug or key (response not shown: it holds the private key)"
    )
    try:
        data = json.loads(out)
    except ValueError:
        raise bad from None
    if not isinstance(data, dict):
        raise bad
    app_id, slug, pem = data.get("id"), data.get("slug"), data.get("pem")
    client_id = data.get("client_id")
    if (
        not isinstance(app_id, int)
        or isinstance(app_id, bool)
        or not isinstance(client_id, str)
        or not client_id
        or not isinstance(slug, str)
        or not slug
        or not isinstance(pem, str)
        or not pem.strip()
    ):
        raise bad
    return AppCredentials(app_id=app_id, client_id=client_id, slug=slug, pem=pem)


def set_secrets(
    repo: str,
    creds: AppCredentials,
    org_secrets_org: str | None,
    environment: str | None = None,
) -> None:
    """Store the App client id and key as Actions secrets; the key goes on stdin only.

    Parameters
    ----------
    repo : str
        ``owner/name``.
    creds : AppCredentials
        The App's id and key.
    org_secrets_org : str | None
        Set them as org secrets of this org, visible to ``repo`` only, instead of
        repo secrets.
    environment : str | None
        Set them as secrets of this deployment environment of ``repo`` instead of
        repo secrets (ignored with ``org_secrets_org``).

    Raises
    ------
    SetupError
        ``gh secret set`` failed; the message never holds the key.
    """
    if org_secrets_org:
        scope = [
            "--org",
            org_secrets_org,
            "--visibility",
            "selected",
            "--repos",
            repo.split("/")[1],
        ]
    elif environment:
        scope = ["--env", environment, "--repo", repo]
    else:
        scope = ["--repo", repo]
    _gh(["secret", "set", CLIENT_ID_VAR, "--body", creds.client_id, *scope])
    _gh(
        ["secret", "set", APP_PEM_VAR, *scope],
        stdin_text=creds.pem,
        secret=creds.pem,
    )


def org_secret_exists(org: str, name: str) -> bool:
    """Return whether ``org`` has the Actions secret ``name`` (a 404 means no).

    Parameters
    ----------
    org : str
        The org login.
    name : str
        The secret's name.

    Returns
    -------
    bool
        True when GitHub returns the secret, False on its 404.

    Raises
    ------
    SetupError
        ``gh`` failed with anything but a 404.
    """
    args = ["api", f"orgs/{org}/actions/secrets/{name}"]
    proc = _gh_proc(args)
    if proc.returncode == 0:
        return True
    if _is_not_found(proc):
        return False
    _fail(args, proc)


def add_repo_to_org_secrets(org: str, repo: str, repo_id: int) -> None:
    """Add ``repo`` to both App secrets' selected repositories in ``org``.

    It adds the one repo (``PUT .../repositories/<repo_id>``) and never replaces a
    secret's list, so the other repos sharing the App keep their access.

    Parameters
    ----------
    org : str
        The org that holds the secrets.
    repo : str
        ``owner/name``, for the messages.
    repo_id : int
        The repo's numeric id.

    Raises
    ------
    SetupError
        A secret doesn't exist in the org (create it once with ``--org-secrets``),
        or ``gh`` failed.
    """
    for name in (CLIENT_ID_VAR, APP_PEM_VAR):
        args = [
            "api",
            "-X",
            "PUT",
            f"orgs/{org}/actions/secrets/{name}/repositories/{repo_id}",
        ]
        proc = _gh_proc(args)
        if _is_not_found(proc):
            raise SetupError(
                f"the org secret {name} isn't set in {org} (or you can't manage "
                f"{org}'s secrets): --existing-app shares the App's org secrets, so "
                "create the App once without --existing-app and with --org-secrets "
                f"(--org {org} --org-secrets), then rerun this for {repo}"
            )
        if proc.returncode != 0:
            _fail(args, proc)


def workflow_uses_environment(repo: str, default_branch: str) -> bool:
    """Return whether the default branch's skills-update workflow uses the environment.

    A skills update never rewrites a repo's ``skills-update.yml``, so an existing
    repo can get this script while its workflow still reads repo secrets. Secrets
    stored only in the environment would then break its nightly run.

    Parameters
    ----------
    repo : str
        ``owner/name``.
    default_branch : str
        The branch whose copy of the workflow runs nightly.

    Returns
    -------
    bool
        True when the job has ``environment: skills-update``; False when it doesn't,
        or the workflow file isn't there.

    Raises
    ------
    SetupError
        ``gh`` failed with anything but a 404, or the file couldn't be decoded.
    """
    ref = urllib.parse.quote(default_branch, safe="")
    args = [
        "api",
        f"repos/{repo}/contents/{WORKFLOW_PATH}?ref={ref}",
        "--jq",
        ".content",
    ]
    proc = _gh_proc(args)
    if _is_not_found(proc):
        return False
    if proc.returncode != 0:
        _fail(args, proc)
    try:
        text = base64.b64decode(proc.stdout).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise SetupError(f"couldn't read {WORKFLOW_PATH} on {repo}") from None
    return _job_uses_environment(text)


def _yaml_lines(text: str) -> list[tuple[int, str]]:
    """Return (indent, content) for each meaningful line: no blanks or comments."""
    out = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        content = raw.lstrip(" ")
        if content and not content.startswith("#"):
            out.append((len(raw) - len(content), raw))
    return out


def _block(lines: list[tuple[int, str]], start: int) -> list[tuple[int, str]]:
    """Return the lines nested under ``lines[start]`` (more indented than it)."""
    indent = lines[start][0]
    body = []
    for line in lines[start + 1 :]:
        if line[0] <= indent:
            break
        body.append(line)
    return body


def _child(lines: list[tuple[int, str]], key: str) -> tuple[int, str] | None:
    """Find ``key`` among the top level of ``lines``; return (index, value)."""
    if not lines:
        return None
    top = lines[0][0]
    for i, (indent, raw) in enumerate(lines):
        match = _KEY_RE.match(raw)
        if indent == top and match and match["key"] == key:
            return i, match["value"].strip()
    return None


def _job_uses_environment(text: str) -> bool:
    """Whether the workflow's ``skills-update`` job has ``environment: skills-update``.

    A small, stdlib-only reading of the block structure: the key must sit directly
    under ``jobs.skills-update`` (not another job, a step or a ``run:`` block), as a
    string or as a mapping whose ``name`` is skills-update.
    """
    lines = _yaml_lines(text)
    jobs = _child(lines, "jobs")
    if jobs is None:
        return False
    job_lines = _block(lines, jobs[0])
    job = _child(job_lines, WORKFLOW_JOB)
    if job is None:
        return False
    body = _block(job_lines, job[0])
    env = _child(body, "environment")
    if env is None:
        return False
    index, value = env
    if value.startswith("{"):
        return _FLOW_NAME_RE.match(value) is not None
    if value and not value.startswith("#"):
        return _NAME_VALUE_RE.match(value) is not None
    name = _child(_block(body, index), "name")
    return name is not None and _NAME_VALUE_RE.match(name[1]) is not None


def ensure_environment(repo: str, default_branch: str) -> None:
    """Create the skills-update environment, limited to the default branch.

    It sets a custom deployment branch policy (never "protected branches only",
    which lets every branch deploy on a repo without classic branch protection) and
    adds the default branch's rule if it's missing. Rerunning it changes nothing.

    Parameters
    ----------
    repo : str
        ``owner/name``.
    default_branch : str
        The one branch allowed to use the environment.

    Raises
    ------
    SetupError
        GitHub refused to create or update the environment (with its error: the
        script never falls back to repo secrets), or the environment allows
        something besides the default branch (an extra rule widens who can mint
        the bot's token).
    """
    env_path = f"repos/{repo}/environments/{ENVIRONMENT}"
    wanted = {"protected_branches": False, "custom_branch_policies": True}
    if _environment_policy(env_path) != wanted:
        # PUT only when needed: a rerun must not rewrite rules an owner added by
        # hand, such as required reviewers.
        _put_environment(env_path, wanted)
    policies_path = f"{env_path}/deployment-branch-policies"
    try:
        listed = json.loads(_gh(["api", policies_path]))
        policies = listed["branch_policies"]
    except (ValueError, KeyError, TypeError):
        raise SetupError(
            f"couldn't read the {ENVIRONMENT} environment's branch policies"
        ) from None
    has_default = False
    extra: list[str] = []
    for policy in policies:
        name, kind = policy.get("name"), policy.get("type", "branch")
        if name == default_branch and kind == "branch":
            has_default = True
        else:
            extra.append(
                f"{kind} {name!r}: gh api -X DELETE {policies_path}/{policy.get('id')}"
            )
    if extra:
        raise SetupError(
            f"the {ENVIRONMENT} environment on {repo} also allows more than the "
            f"default branch {default_branch}, so other branches could mint the bot's "
            "token. Remove each extra rule, then rerun:\n  " + "\n  ".join(extra)
        )
    if not has_default:
        _gh(
            [
                "api",
                "-X",
                "POST",
                policies_path,
                "-f",
                f"name={default_branch}",
                "-f",
                "type=branch",
            ]
        )


def _environment_policy(env_path: str) -> dict[str, Any] | None:
    """Return the environment's deployment branch policy, or None when unknown.

    None covers a missing environment and any failed read: the PUT that follows
    then creates it, or reports the real error.
    """
    proc = _gh_proc(["api", env_path, "--jq", ".deployment_branch_policy"])
    if proc.returncode != 0:
        return None
    try:
        policy = json.loads(proc.stdout)
    except ValueError:
        return None
    return policy if isinstance(policy, dict) else None


def _put_environment(env_path: str, policy: dict[str, Any]) -> None:
    """Create or update the environment with ``policy`` (see ``ensure_environment``)."""
    args = ["api", "-X", "PUT", env_path, "--input", "-"]
    proc = _gh_proc(args, stdin_text=json.dumps({"deployment_branch_policy": policy}))
    if proc.returncode != 0:
        _fail(args, proc)


def leftover_copies(repo: str, *, org_owned: bool) -> tuple[list[str], list[str]]:
    """Return the skills-update secrets ``repo`` can still read outside the environment.

    A job that drops ``environment:`` still reads repo and org secrets, so any copy
    left there keeps the branch gap open.

    Parameters
    ----------
    repo : str
        ``owner/name``.
    org_owned : bool
        Also list the org secrets visible to the repo.

    Returns
    -------
    tuple[list[str], list[str]]
        The repo-level names, then the org-level names (in ``SKILLS_UPDATE_VARS`` order).
    """

    def names(path: str) -> set[str]:
        out = _gh(["api", "--paginate", path, "--jq", ".secrets[].name"])
        return {line.strip() for line in out.splitlines() if line.strip()}

    repo_level = names(f"repos/{repo}/actions/secrets")
    org_level = (
        names(f"repos/{repo}/actions/organization-secrets") if org_owned else set()
    )
    return (
        [n for n in SKILLS_UPDATE_VARS if n in repo_level],
        [n for n in SKILLS_UPDATE_VARS if n in org_level],
    )


def names_in_environment(repo: str) -> list[str]:
    """Return the skills-update secrets already set in ``repo``'s environment.

    Parameters
    ----------
    repo : str
        ``owner/name``.

    Returns
    -------
    list[str]
        The names in ``SKILLS_UPDATE_VARS`` order; other secrets are ignored.

    Raises
    ------
    SetupError
        The list could not be read.
    """
    out = _gh(
        [
            "api",
            "--paginate",
            f"repos/{repo}/environments/{ENVIRONMENT}/secrets",
            "--jq",
            ".secrets[].name",
        ]
    )
    present = {line.strip() for line in out.splitlines() if line.strip()}
    return [n for n in SKILLS_UPDATE_VARS if n in present]


def move_steps(
    repo: str,
    repo_id: int,
    org: str | None,
    repo_left: Sequence[str],
    org_left: Sequence[str],
) -> list[str]:
    """Say how to remove each copy of a secret left outside the environment.

    Nothing is deleted here: the person runs these. An org secret may be shared
    with other repos (``--existing-app``), so it is only taken off this repo's list,
    never deleted.

    Parameters
    ----------
    repo : str
        ``owner/name``.
    repo_id : int
        The repo's numeric id (an org secret's repository list is keyed by it).
    org : str | None
        The org that owns the repo, for org-level copies.
    repo_left, org_left : Sequence[str]
        The leftover names, from ``leftover_copies``.

    Returns
    -------
    list[str]
        One command per copy; empty when nothing is left over. Callers print
        ``LEFTOVER_WARNING`` once after them.
    """
    steps = [f"gh secret delete {name} --repo {repo}" for name in repo_left]
    steps += [
        f"gh api -X DELETE orgs/{org}/actions/secrets/{name}/repositories/{repo_id}"
        f"  (takes {repo} off the org secret; that works when its visibility is "
        "`selected`. For `all` or `private` visibility, GitHub refuses (409): switch "
        f"it to `selected` with the other repos that use it, leaving out {repo}, or "
        "delete it if only this repo used it. Never delete an org secret, or the "
        "App's old key, that other repos still use)"
        for name in org_left
    ]
    return steps


def _workflow_line_missing(repo: str, branch: str) -> SetupError:
    return SetupError(
        f"{WORKFLOW_PATH} on {repo}'s default branch {branch} doesn't run in the "
        f"{ENVIRONMENT} environment, so secrets stored there would break its nightly "
        f"run. Add these lines under its `skills-update:` job (if the job already "
        "has an `environment:` key, replace that key with them rather than adding a "
        "second one), merge that first, then rerun:\n    environment:\n"
        f"      name: {ENVIRONMENT}\n      deployment: false"
    )


def write_lane_file(path: Path, author: str, branch: str = LANE_BRANCH) -> bool:
    """Create the skills-update lane file, or add ``author`` to an existing one.

    Parameters
    ----------
    path : Path
        Usually ``.github/skills-update-lane.json``.
    author : str
        The update PR's author login, ``<slug>[bot]`` for an App.
    branch : str
        The update branch, used only when the file doesn't name one.

    Returns
    -------
    bool
        Whether the file changed.

    Raises
    ------
    SetupError
        The existing file isn't a JSON object with an ``authors`` list.
    """
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            raise SetupError(f"{path} is not valid JSON; fix or remove it") from None
        if not isinstance(loaded, dict) or not isinstance(
            loaded.get("authors", []), list
        ):
            raise SetupError(
                f'{path} must be a JSON object like {{"branch": ..., "authors": [...]}}'
            )
        data = loaded
    before = json.dumps(data, sort_keys=True)
    data.setdefault("branch", branch)
    authors = data.setdefault("authors", [])
    if author not in authors:
        authors.append(author)
    if path.exists() and json.dumps(data, sort_keys=True) == before:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True


def _new_state() -> str:
    return secrets.token_urlsafe(24)


def _free_port() -> int:
    """Return a loopback port nothing listens on right now (for the paste path)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ask(prompt: str) -> str:
    """Print ``prompt`` and read one line from stdin ("" at end of input)."""
    print(prompt, end="", flush=True)
    return sys.stdin.readline()


def _show(target: str, what: str, no_browser: bool) -> None:
    """Open ``target`` in the browser, or print it when that's off or fails."""
    if no_browser or not webbrowser.open(target):
        print(f"Open {what}: {target}")
    else:
        print(f"Opened {what} in your browser: {target}")


class Preflight(NamedTuple):
    """What the preflight learned about the repo.

    Attributes
    ----------
    owner_type : str
        ``"User"`` or ``"Organization"``, from the repo's ``owner.type``.
    repo_id : int
        The repo's numeric id (for adding it to an org secret's repositories).
    root : Path | None
        The local git work tree's root (where the lane file goes); None when the
        lane file isn't wanted.
    default_branch : str
        The branch the environment's policy allows (the only one that may mint the
        bot's token).
    """

    owner_type: str
    repo_id: int
    root: Path | None
    default_branch: str


def _repo_root() -> Path:
    """Return the root of the git work tree the script runs in.

    Raises
    ------
    SetupError
        Not inside a git work tree, or ``git`` is missing.
    """
    try:
        proc = subprocess.run(  # nosec B603 B607 -- fixed git argv, no shell
            ["git", "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise SetupError("git is not installed or not on PATH") from None
    root = proc.stdout.strip()
    if proc.returncode != 0 or not root:
        raise SetupError(
            "run this from inside the repo's git checkout: the lane file goes in "
            "its .github/ (or pass --no-lane)"
        )
    return Path(root)


def _preflight(repo: str, *, want_root: bool) -> Preflight:
    """Refuse unless in a git checkout and ``gh`` is logged in with admin on ``repo``.

    Parameters
    ----------
    repo : str
        ``owner/name``.
    want_root : bool
        Resolve the git work tree's root (the lane file is wanted).

    Returns
    -------
    Preflight
        The repo owner's type and the work tree's root.
    """
    root = _repo_root() if want_root else None
    try:
        _gh(["auth", "status"])
    except SetupError:
        raise SetupError("gh is not logged in: run `gh auth login` first") from None
    out = _gh(
        [
            "api",
            f"repos/{repo}",
            "--jq",
            (
                "{admin: .permissions.admin, owner_type: .owner.type, id: .id, "
                "default_branch: .default_branch}"
            ),
        ]
    )
    try:
        info = json.loads(out)
    except ValueError:
        raise SetupError(f"couldn't read {repo}'s permissions from gh") from None
    if not isinstance(info, dict) or info.get("admin") is not True:
        raise SetupError(
            f"you need admin on {repo} to set its Actions secrets "
            "(ask an admin to run this, or to grant you admin)"
        )
    repo_id = info.get("id")
    if not isinstance(repo_id, int) or isinstance(repo_id, bool):
        raise SetupError(f"couldn't read {repo}'s id from gh")
    default_branch = info.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        raise SetupError(f"couldn't read {repo}'s default branch from gh")
    return Preflight(
        owner_type=str(info.get("owner_type")),
        repo_id=repo_id,
        root=root,
        default_branch=default_branch,
    )


def _check_owner(
    repo: str, owner_type: str, org: str | None, org_secrets: bool
) -> None:
    """Refuse an App the repo couldn't install: a private App stays on its owner."""
    owner = repo.split("/")[0]
    if owner_type == "User":
        if org or org_secrets:
            raise SetupError(
                f"{repo} is a personal repo of {owner}, not an org's: drop --org "
                "and --org-secrets (the App and its secrets belong to the user)"
            )
        login = _gh(["api", "user", "--jq", ".login"]).strip()
        if login.lower() != owner.lower():
            raise SetupError(
                f"only {owner} can create the App for the personal repo {repo} "
                f"(you are {login}): a private App installs only on its owner's "
                f"repos. Ask {owner} to run this, or set a SKILLS_UPDATE_TOKEN PAT."
            )
        return
    if owner_type == "Organization":
        if not org:
            raise SetupError(
                f"{repo} belongs to the org {owner}: pass --org {owner} so the App "
                "is owned by the org (a private App only installs on its owner)"
            )
        if org.lower() != owner.lower():
            raise SetupError(
                f"--org {org} doesn't own {repo}; a private App can only be "
                f"installed on its owner's repos (use --org {owner})"
            )
        return
    raise SetupError(f"{repo}'s owner has an unexpected type: {owner_type!r}")


def _create_app(args: argparse.Namespace) -> AppCredentials:
    """Run steps 1-4: post the manifest, take the redirect, convert the code."""
    state = _new_state()
    action = registration_url(args.org) + "?state=" + state
    with tempfile.TemporaryDirectory(prefix="skills-update-app-") as tmp:
        form = Path(tmp) / "create-app.html"

        def publish(port: int) -> None:
            redirect = f"http://127.0.0.1:{port}{CALLBACK_PATH}"
            manifest = build_manifest(args.repo, redirect, args.name)
            form.write_text(form_html(action, manifest, state))
            _show(form.as_uri(), "the App form", args.no_browser)
            print(
                "On GitHub's page, check the name (it must be unique on GitHub) and "
                "click Create."
            )

        code: str | None = None
        try:
            if not args.no_browser:
                try:
                    code = wait_for_callback(
                        args.port, state, LISTEN_TIMEOUT, ready=publish
                    )
                except TimeoutError:
                    print("No redirect reached the local listener.")
            else:
                publish(args.port or _free_port())
            if code is None:
                print(
                    "After you click Create, GitHub sends your browser to "
                    f"http://127.0.0.1:<port>{CALLBACK_PATH}?code=...; that page may "
                    "not load. Copy the full address from the address bar."
                )
                pasted = _ask("Paste the redirect URL (or just the code): ")
                code = parse_callback(pasted, state, allow_bare=True)
        except ValueError as exc:
            raise SetupError(str(exc)) from None
    print("Converting the manifest into the App...")
    return convert_manifest(code)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create (or install) the GitHub App the nightly skills update runs as, "
            "store its secrets, and add its bot to the review gate's lane file."
        )
    )
    parser.add_argument("--repo", required=True, help="owner/name of the repo")
    parser.add_argument(
        "--org", help="create the App under this org (required for org-owned repos)"
    )
    parser.add_argument(
        "--org-secrets",
        action="store_true",
        help="set the secrets once as org secrets visible to --repo (needs --org; "
        "refused if the org already has them: use --existing-app)",
    )
    parser.add_argument(
        "--existing-app",
        metavar="SLUG",
        help="the org's App and its org secrets already exist: add --repo to the "
        "org secrets, install the App and write the lane file (org repos only)",
    )
    parser.add_argument(
        "--environment-only",
        action="store_true",
        help=f"only create the {ENVIRONMENT} environment (default branch only) and "
        "print how to set or move the App or PAT secrets into it; no App",
    )
    parser.add_argument(
        "--branch",
        default=LANE_BRANCH,
        help="the update branch for a new lane file, if the workflow overrides the "
        f"action's branch input (default: {LANE_BRANCH})",
    )
    parser.add_argument(
        "--no-lane", action="store_true", help="don't write the lane file"
    )
    parser.add_argument("--name", help="App name (default: <repo-name>-skills-update)")
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="local port for GitHub's redirect (default: any free port)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="print the pages to open, and read the pasted redirect URL from stdin",
    )
    return parser


def _validate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    owner, _, name = args.repo.partition("/")
    if not (owner and _NAME_RE.match(owner) and name and _NAME_RE.match(name)):
        parser.error("--repo must be owner/name")
    if args.org_secrets and not args.org:
        parser.error("--org-secrets needs --org")
    if args.environment_only and (args.org_secrets or args.existing_app):
        parser.error(
            "--environment-only can't be used with --org-secrets or --existing-app: "
            "org secrets can't be limited to a branch"
        )
    if args.existing_app and not _NAME_RE.match(args.existing_app):
        parser.error("--existing-app must be the App's slug")
    if args.org and not _NAME_RE.match(args.org):
        parser.error("--org must be an org login")
    if not _BRANCH_RE.match(args.branch) or ".." in args.branch:
        parser.error("--branch must be a branch name")


def _check_existing_app(repo: str, owner_type: str, org: str | None) -> None:
    """Refuse ``--existing-app`` unless the repo is the org's and ``--org`` matches."""
    if owner_type == "User":
        raise SetupError(
            f"--existing-app shares an org's App through its org secrets, and {repo} "
            "is a personal repo: each personal repo needs its own App (rerun without "
            "--existing-app), or a SKILLS_UPDATE_TOKEN PAT"
        )
    _check_owner(repo, owner_type, org, org_secrets=False)


def _recovery(
    args: argparse.Namespace, creds: AppCredentials, environment: str | None
) -> str:
    """Say how to finish by hand after the key couldn't be stored."""
    repo: str = args.repo
    slug = creds.slug
    settings = (
        f"https://github.com/organizations/{args.org}/settings/apps/{slug}"
        if args.org
        else f"https://github.com/settings/apps/{slug}"
    )
    if args.org_secrets:
        scope = f"--org {args.org} --visibility selected --repos {repo.split('/')[1]}"
        finish = f"then rerun with --existing-app {slug} --org {args.org}."
    else:
        scope = (
            f"--env {environment} --repo {repo}" if environment else f"--repo {repo}"
        )
        finish = (
            f"then install the App on {repo} at "
            f"https://github.com/apps/{slug}/installations/new and add "
            f'"{slug}[bot]" to the authors in {LANE_FILE}.'
        )
    return (
        f"The App {slug} (id {creds.app_id}) was created, but its key was not stored "
        f"and this script keeps no copy. Generate a new private key at {settings}, "
        f"run `gh secret set {CLIENT_ID_VAR} {scope} "
        f"--body {creds.client_id}` and "
        f"`gh secret set {APP_PEM_VAR} {scope} < the-key.pem`, delete the "
        f"downloaded key, {finish}"
    )


def _prepare_environment(repo: str, checked: Preflight) -> str:
    """Create the environment, check the workflow uses it, and return its name.

    It creates the environment before the workflow check; a refusal there leaves an
    empty, default-branch-only environment behind, which is harmless.
    """
    ensure_environment(repo, checked.default_branch)
    if not workflow_uses_environment(repo, checked.default_branch):
        raise _workflow_line_missing(repo, checked.default_branch)
    return ENVIRONMENT


def _org_gap_note() -> str:
    """Say that org secrets leave the branch gap open."""
    return (
        "Org secrets can't be limited to a branch: a workflow on any branch can "
        "read them and mint the bot's token. For a per-repo App in the "
        f"{ENVIRONMENT} environment (default branch only), run without "
        "--org-secrets / --existing-app."
    )


def _environment_only(args: argparse.Namespace) -> None:
    """Create the environment and print how to put the secrets in it; no App."""
    repo: str = args.repo
    checked = _preflight(repo, want_root=False)
    environment = _prepare_environment(repo, checked)
    repo_left, org_left = leftover_copies(
        repo, org_owned=checked.owner_type == "Organization"
    )
    scope = f"--env {environment} --repo {repo}"
    owner = repo.split("/")[0]
    settings = (
        f"https://github.com/organizations/{owner}/settings/apps/<app-slug>"
        if checked.owner_type == "Organization"
        else "https://github.com/settings/apps/<app-slug>"
    )
    app_names = {CLIENT_ID_VAR, APP_PEM_VAR}
    app_shared = bool(app_names & set(org_left))
    pem_phrase = "an additional private key" if app_shared else "a new private key"
    print(
        f"The {environment} environment of {repo} is ready: only the default branch "
        f"{checked.default_branch} can use it."
    )
    try:
        have = set(names_in_environment(repo))
    except SetupError as exc:
        have = set()
        print(
            f"Couldn't check which secrets are already set ({exc}); "
            f"gh secret list {scope} shows them."
        )
    if have:
        names = ", ".join(n for n in SKILLS_UPDATE_VARS if n in have)
        print(f"Already set in the environment: {names}.")
    client_cmd = f"gh secret set {CLIENT_ID_VAR} {scope} --body <client-id>"
    pem_cmd = f"gh secret set {APP_PEM_VAR} {scope} < the-key.pem"
    pem_step_shown = False
    lone_app = app_names & have
    if len(lone_app) == 1:
        # The workflow fails on half an App even with the PAT set ("Detect
        # configured secrets"), so this is never complete: show the missing half.
        if APP_PEM_VAR in have:
            print(
                f"Set the App's other secret: copy its Client ID from {settings}, "
                f"then run {client_cmd}."
            )
        else:
            print(
                f"Set the App's other secret: generate {pem_phrase} on {settings}, run "
                f"{pem_cmd}, then delete the downloaded file."
            )
            pem_step_shown = True
        if PAT_VAR in have:
            (lone,) = lone_app
            print(
                "    Until then the nightly run fails, even with "
                f"{PAT_VAR} set. To use the PAT alone instead, delete the "
                f"lone App secret: gh secret delete {lone} {scope}"
            )
    elif PAT_VAR in have or app_names <= have:
        print("Nothing to set.")
    else:
        print(
            "Put the secrets in it (each `gh secret set` prompts or reads stdin; never "
            "put a token in argv):\n"
            f"  - A PAT: gh secret set {PAT_VAR} {scope}\n"
            f"  - A GitHub App: copy its Client ID from {settings}, run {client_cmd}, "
            f"generate {pem_phrase} on the same page, run {pem_cmd}, then delete the "
            "downloaded file."
        )
        pem_step_shown = True
    # The old key is only worth deleting once a new one replaced it here.
    if pem_step_shown and APP_PEM_VAR in repo_left and not app_shared:
        print(
            "    Once the nightly run works, delete the old key on the App's page "
            "too: this script never kept it, so it can't be moved."
        )
    if app_shared:
        print(
            "    The App's secrets are shared org secrets: keep the App's old key and "
            "the org secrets, other repos use them."
        )
    steps = move_steps(repo, checked.repo_id, owner, repo_left, org_left)
    if steps:
        print("Then remove the copies outside the environment:")
        for line in steps:
            print(f"  - {line}")
        print(f"    {LEFTOVER_WARNING}")
    print(
        'Prove it: run "skills update" by hand '
        f"(gh workflow run skills-update.yml --repo {repo})."
    )


def _run(args: argparse.Namespace) -> None:
    repo: str = args.repo
    checked = _preflight(repo, want_root=not args.no_lane)
    done: list[str] = []
    environment: str | None = None
    org_mode = bool(args.org_secrets or args.existing_app)
    if args.existing_app:
        slug = args.existing_app
        _check_existing_app(repo, checked.owner_type, args.org)
        add_repo_to_org_secrets(args.org, repo, checked.repo_id)
        done.append(
            f"Added {repo} to the org secrets {CLIENT_ID_VAR} and "
            f"{APP_PEM_VAR} of {args.org} (other repos keep theirs)."
        )
    else:
        _check_owner(repo, checked.owner_type, args.org, args.org_secrets)
        if not args.org_secrets:
            # Before the clicks: a failure here costs nothing on GitHub.
            environment = _prepare_environment(repo, checked)
        client_id_name = CLIENT_ID_VAR
        if args.org_secrets and org_secret_exists(args.org, client_id_name):
            raise SetupError(
                f"the org secret {client_id_name} already exists in {args.org}: "
                "it belongs to an existing App, and this script never overwrites it. "
                f"Rerun with --existing-app <that App's slug> --org {args.org} to add "
                f"{repo} to it."
            )
        creds = _create_app(args)
        slug = creds.slug
        done.append(
            f"Created the App {slug} (id {creds.app_id}, client id {creds.client_id})."
        )
        try:
            set_secrets(
                repo, creds, args.org if args.org_secrets else None, environment
            )
        except SetupError as exc:
            raise SetupError(f"{exc}\n{_recovery(args, creds, environment)}") from None
        if args.org_secrets:
            where = f"org {args.org}, visible to {repo}"
        elif environment:
            where = (
                f"the {ENVIRONMENT} environment of {repo} (default branch "
                f"{checked.default_branch} only)"
            )
        else:
            where = repo
        done.append(
            f"Set {CLIENT_ID_VAR} and {APP_PEM_VAR} on {where}."
        )
    install = f"https://github.com/apps/{slug}/installations/new"
    check = (
        'run "skills update" by hand from the Actions tab '
        f"(gh workflow run skills-update.yml --repo {repo})"
    )
    _show(install, "the App's install page", args.no_browser)
    reply = _ask(f"Install it on {repo} only, then press Enter here: ")
    confirmed = reply != ""
    if confirmed:
        done.append(f"Install page opened for {repo} (you confirmed the install).")
    else:
        print()
        done.append(
            "The install was not confirmed: no answer reached this script "
            f"(end of input). Install the App on {repo} only at {install}, then "
            f"{check} to prove it."
        )
    author = f"{slug}[bot]"
    lane_changed = False
    if checked.root is not None:
        lane_changed = write_lane_file(checked.root / LANE_FILE, author, args.branch)
        state = "added" if lane_changed else "already lists"
        done.append(f"{LANE_FILE} {state} {author}.")
    if org_mode:
        done.append(_org_gap_note())
    leftovers: list[str] = []
    copies_left = False  # leftovers are removal commands, so warn under them
    if environment:
        # The App exists by now: a failed read-only check must not abort (a rerun
        # would make a second App), so it becomes a Next line instead.
        try:
            repo_left, org_left = leftover_copies(
                repo, org_owned=checked.owner_type == "Organization"
            )
        except SetupError as exc:
            leftovers = [
                (
                    "couldn't check for copies of the secrets outside the "
                    f"environment ({exc}). Check by hand: gh api --paginate "
                    f"repos/{repo}/actions/secrets --jq '.secrets[].name' (and "
                    ".../actions/organization-secrets for an org repo), and remove "
                    "any SKILLS_UPDATE_* copy there: it keeps the gap open."
                )
            ]
        else:
            leftovers = move_steps(repo, checked.repo_id, args.org, repo_left, org_left)
            copies_left = bool(leftovers)
    print("\nDone:")
    for line in done:
        print(f"  - {line}")
    print("Next:")
    for line in leftovers:
        print(f"  - {line}")
    if copies_left:
        print(f"    {LEFTOVER_WARNING}")
    if lane_changed:
        print(
            f"  - Commit {LANE_FILE} and merge it to the default branch: the review "
            "gate reads it from there."
        )
    elif args.no_lane:
        print(
            f'  - Add "{author}" to the authors in {LANE_FILE} on the default branch '
            "so the review gate's skills-update lane accepts its PRs."
        )
    print(f"  - Prove the install: {check}.")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the setup; return 0 on success, 1 on a refusal or failure.

    Parameters
    ----------
    argv : Sequence[str] | None
        Command-line arguments; ``sys.argv[1:]`` when None.

    Returns
    -------
    int
        The exit code.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    _validate(parser, args)
    try:
        if args.environment_only:
            _environment_only(args)
        else:
            _run(args)
    except SetupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
