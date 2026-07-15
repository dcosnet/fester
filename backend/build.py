import sys
import os
import logging
import subprocess
from io import StringIO

from backend.snapshot import create_snapshot
from backend.scheduler import build_distcc_hosts
from backend.cache_local import make_build_key, cache_hit, cache_store
from backend.compiler_env import build_ccache_env

log = logging.getLogger(__name__)


def run_cmd(cmd, cwd, env):
    p = subprocess.Popen(
        cmd,
        shell=True,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True
    )

    log_lines = []
    for line in p.stdout:
        log.info("[build] %s", line.rstrip())
        log_lines.append(line)

    p.wait()
    return p.returncode, "".join(log_lines)


def build_target(project, snapshot, target, nodes):
    env = os.environ.copy()

    # ----------------------------
    # distcc layer
    # ----------------------------
    env["DISTCC_HOSTS"] = build_distcc_hosts(nodes)

    # ----------------------------
    # ccache layer (NEW)
    # ----------------------------
    cc_env = build_ccache_env(project)
    env.update(cc_env)

    build_env = project.get("build_env", {})
    env.update(build_env)

    key = make_build_key(
        snapshot["hash"],
        target,
        build_env
    )

    log.info("target=%s", target)
    log.info("cache_key=%s", key)

    # ----------------------------
    # top-level build cache
    # ----------------------------
    if cache_hit(key):
        log.info("BUILD CACHE HIT (skipping full compile)")
        return 0

    cmd = project["targets"][target]

    code, build_log = run_cmd(cmd, snapshot["path"], env)

    if code == 0:
        cache_store(key, build_log)

    return code


def run_release(project):
    snapshot = create_snapshot(project["source"])
    nodes = project.get("nodes_override", []) or []

    results = {}

    for target in project["targets"]:
        results[target] = build_target(project, snapshot, target, nodes)

    return results


if __name__ == "__main__":
    import json

    with open(sys.argv[1]) as f:
        project = json.load(f)

    run_release(project)
