"""Publish only tracker state, without replaying a stale checkout."""

import base64
import os
import subprocess
import sys


GENERATED_FILES = ("data/history.json", "data/cities.json")


def git(*args, **kwargs):
    env = os.environ.copy()
    token = env.pop("GH_HISTORY_TOKEN", None)
    for secret in ("APIFY_TOKEN", "APIFY_API_URL", "APIFY_ACTOR_ID", "NTFY_TOKEN", "NTFY_TOPIC"):
        env.pop(secret, None)
    if token and args[0] in {"fetch", "push"}:
        credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        server = env.get("GITHUB_SERVER_URL", "https://github.com")
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"http.{server}/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {credential}")
    return subprocess.run(["git", *args], check=kwargs.pop("check", True), env=env, **kwargs)


def git_text(*args):
    return git(*args, capture_output=True, text=True).stdout.strip()


def main(sync=False):
    branch = os.environ.get("GITHUB_REF_NAME")
    if os.environ.get("GITHUB_REF_TYPE") != "branch" or not branch:
        raise RuntimeError("Fare history can only be written to a branch.")
    ref = f"refs/heads/{branch}"
    git("check-ref-format", ref)
    git("fetch", "--no-tags", "origin", ref)
    if sync:
        git("merge", "--ff-only", "FETCH_HEAD")
        return
    if git_text("rev-parse", "HEAD") != git_text("rev-parse", "FETCH_HEAD"):
        raise RuntimeError("The branch moved while tracking. The next run will use the new checkout.")

    if git("diff", "--cached", "--quiet", check=False).returncode != 0:
        raise RuntimeError("Unexpected staged changes before publishing fare history.")
    git("add", "--", *GENERATED_FILES)
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        print("No fare-history changes to commit.")
        return

    git("-c", "user.name=github-actions[bot]",
        "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-m", "Update fare history [skip ci]")
    git("push", "origin", f"HEAD:{ref}")


if __name__ == "__main__":
    try:
        main(sync=sys.argv[1:] == ["--sync"])
    except (RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
