"""Reach the running local Herdr core from the background service, which has no terminal of its own."""
import json
import subprocess

from . import team_launch


def environment():
    return {**team_launch._environment({'profile': 'default'}), 'PATH': team_launch.worker_path()}


def herdr():
    # `hc connect` starts a stopped core. Only use one that is already running.
    core = json.loads(subprocess.check_output(['hc', 'server', 'status', '--json'], env=environment(), timeout=5,
                                              stderr=subprocess.DEVNULL))['core']['id']
    return team_launch._core(core)
