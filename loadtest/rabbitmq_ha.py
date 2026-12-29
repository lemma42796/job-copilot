"""宿主机手动运行。只对专用 Compose 项目注入故障。"""
import asyncio
import json
import subprocess
from pathlib import Path
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
NODES = ("rabbitmq", "rabbitmq-2", "rabbitmq-3")
COMPOSE = ["docker", "compose", "-p", "jobcopilot-rabbit-ha-loadtest",
           "-f", "docker-compose.yml", "-f", "loadtest/project_chat.compose.yml",
           "-f", "docker/rabbitmq.compose.yml"]


def compose(*args):
    return subprocess.check_output([*COMPOSE, *args], cwd=ROOT, text=True, timeout=35)


def topology(probe=None):
    names = {"jobcopilot.jobs" + suffix + dead
             for suffix in (".project-index", ".project-chat") for dead in ("", ".dead")}
    if probe:
        names.update([probe, probe + ".dead"])
    expected = {"rabbit@" + node for node in NODES}
    deadline = monotonic() + 90
    while monotonic() < deadline:
        try:
            rows = json.loads(compose("exec", "-T", "rabbitmq", "rabbitmqctl", "--formatter", "json",
                                      "list_queues", "name", "type", "members", "online", "leader", "consumers"))
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            sleep(2)
            continue
        ready = {q["name"]: q["leader"] for q in rows if q["name"] in names and q["type"] == "quorum"
                 and set(q["members"] or []) == expected and set(q["online"] or []) == expected
                 and q["leader"] in expected
                 and (q["name"] == probe or q["name"].endswith(".dead") or q["consumers"] > 0)}
        legacy = {"jobcopilot.jobs", "jobcopilot.jobs.dead"}
        if any(q["name"] in legacy for q in rows):
            raise RuntimeError("仍存在旧通用队列或其死信队列，请先核对遗留消息并下线旧队列")
        if ready.keys() == names:
            print(json.dumps(ready), flush=True)
            return ready
        sleep(2)
    raise RuntimeError("队列拓扑不满足三副本全部在线")


async def main():
    topology()
    code = (ROOT / "loadtest/rabbitmq_probe.py").read_text()
    child = await asyncio.create_subprocess_exec(
        *COMPOSE, "exec", "-T", "api", "python", "-u", "-c", code, "fault",
        cwd=ROOT, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    stopped = set()
    actions = ["leader", "stop-leader", "stop-second", "restore-second", "restore-leader"]
    try:
        while line := await asyncio.wait_for(child.stdout.readline(), 100):
            print(line.decode().rstrip(), flush=True)
            if not line.startswith(b"CONTROL "):
                continue
            _, action, *args = line.decode().split()
            if not actions or actions.pop(0) != action:
                raise RuntimeError("探针步骤错误")
            if action == "leader":
                probe, = args
                leader = topology(probe)[probe].split("@")[1]
            elif action.startswith("stop-"):
                if action == "stop-second":
                    connected, = args
                    second, = set(NODES) - {leader, connected}
                node = leader if action == "stop-leader" else second
                stopped.add(node)
                compose("stop", "-t", "0", node)
            else:
                node = leader if action == "restore-leader" else second
                compose("start", node)
                stopped.remove(node)
                if action == "restore-leader":
                    topology(probe)
            child.stdin.write((leader + "\n").encode())
            await child.stdin.drain()
        if await child.wait() or actions:
            raise RuntimeError("故障探针未成功完成")
        topology()
    finally:
        if child.returncode is None:
            child.terminate()
            await child.wait()
        if stopped:
            compose("start", *sorted(stopped))


if __name__ == "__main__":
    asyncio.run(main())
