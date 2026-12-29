"""One mixed load run, then one isolated baseline/HA commit comparison."""

import argparse
import json
import math
import re
import subprocess as sp
import time
import traceback
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
K = ["kubectl", "--context", "orbstack", "-n", "jobcopilot-lab"]
clock = time.monotonic


def command(args, timeout=60):
    return sp.check_output(args, cwd=ROOT, text=True, timeout=timeout)


def error(exc):
    reasons = []
    while exc and len(reasons) < 6:
        reasons.append(f"{type(exc).__name__}: {exc}"[:300])
        exc = exc.__cause__ or exc.__context__
    return reasons


def stop(p):
    if p.poll() is None:
        p.terminate()
        p.wait(timeout=10)


def prepare(c):
    for _ in range(50):
        try:
            if c.get("/v1/health", timeout=2).raise_for_status().json()["env"] != "test":
                raise ValueError("Expected test API")
            break
        except httpx.TransportError:
            time.sleep(0.2)
    else:
        raise TimeoutError("port-forward")

    def post(path, data):
        return c.post(path, json=data).raise_for_status().json()

    token = post(
        "/api/auth/register",
        dict(
            email=f"lab+{uuid.uuid4()}@jobcopilot.local",
            password=str(uuid.uuid4()),
            name="混合复测",
        ),
    )["access_token"]
    c.headers["Authorization"] = "Bearer " + token
    project = int(post("/api/projects", dict(name="混合复测"))["id"])
    path = f"/api/projects/{project}"
    name = "loadtest-queue.md"
    doc = post(
        path + "/documents",
        dict(
            name=name,
            content="# 队列\n\nqueue-fixture-token：消息由 Worker 消费，执行进度通过 SSE 返回。\n",
        ),
    )
    post(path + "/search", dict(name=name, query="队列"))
    for _ in range(120):
        if (
            c.get(path + f"/documents/{doc['id']}/index").raise_for_status().json()["index_state"]
            == "ready"
        ):
            break
        time.sleep(0.5)
    else:
        raise TimeoutError("index")
    # The API reuses empty drafts. Use the original isolated session fixture.
    sql = (
        f"INSERT INTO project_sessions(project_id,title) SELECT {project},'混合复测' "
        "FROM generate_series(1,40) RETURNING id"
    )
    ids = command(
        K
        + [
            "exec",
            "postgres-0",
            "--",
            "psql",
            "-U",
            "lab",
            "-d",
            "lab",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ]
    ).split()
    if len(set(ids)) != 40:
        raise RuntimeError("Expected 40 independent sessions")
    return path, ids


def chat(c, path, s):
    try:
        url = f"{path}/sessions/{s}/turns"
        rid = (
            c.post(
                url,
                json=dict(
                    content="[project-chat-loadtest] 请从测试笔记解释队列流程。",
                    turn_id=str(uuid.uuid4()),
                    mode="auto",
                    reasoning_effort="medium",
                ),
            )
            .raise_for_status()
            .json()["id"]
        )
        with c.stream("GET", f"{url}/{rid}/stream", params={"delta": "true", "cursor": ""}) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if line.startswith("data:"):
                    state = json.loads(line[5:])["state"]
                    if state in ("succeeded", "interrupted", "failed", "paused"):
                        return dict(session=s, state=state)
        raise EOFError("SSE ended before terminal state")
    except Exception as exc:
        return dict(session=s, state="error", error=error(exc))


def traffic(c, path, worker, end, out):
    rows = []
    with (out / f"client-{worker}.jsonl").open("w") as f:
        while clock() < end:
            rid = f"{worker}-{len(rows)}"
            row = dict(id=rid, ts=time.time(), connect=False)

            def trace(name, info):
                if name == "connection.connect_tcp.started":
                    row["connect"] = True
                if name.endswith(".failed"):
                    row["stage"] = name

            start = clock()
            try:
                r = c.get(
                    path + "/documents?probe=" + rid,
                    headers={"X-Request-ID": rid},
                    timeout=6,
                    extensions={"trace": trace},
                )
                row["status"] = r.status_code
                r.raise_for_status()
            except Exception as exc:
                row.update(kind=type(exc).__name__, error=error(exc))
            row["ms"] = round((clock() - start) * 1000, 3)
            rows.append(row)
            print(json.dumps(row), file=f)
            if "error" in row:
                time.sleep(0.02)
    return rows


def mixed(out):
    with ExitStack() as stack:

        def spawn(args, file):
            log = stack.enter_context((out / file).open("w"))
            p = sp.Popen(K + args, stdout=log, stderr=sp.STDOUT)
            stack.callback(stop, p)
            return p

        replicas = {}
        for app in ("api", "worker"):
            dep = json.loads(command(K + ["get", "deployment/" + app, "-o", "json"]))
            replicas[app] = dep["status"].get("readyReplicas", 0)
            cm = dep["spec"]["template"]["spec"]["containers"][0]["envFrom"][0]["configMapRef"][
                "name"
            ]
            env = json.loads(command(K + ["get", "configmap/" + cm, "-o", "json"]))["data"]
            if (
                env["JOBCOPILOT_ENV"] != "test"
                or env["JOBCOPILOT_LLM_PROVIDER"] != "stub"
                or env["JOBCOPILOT_STUB_PROJECT_CHAT_LOADTEST"] != "true"
            ):
                raise RuntimeError("Expected isolated stub deployment")
        forward = spawn(
            ["port-forward", "--address", "127.0.0.1", "svc/nginx", ":8000"], "forward.log"
        )
        for _ in range(100):
            match = re.search(r"127\.0\.0\.1:(\d+) ->", (out / "forward.log").read_text())
            if match:
                break
            if forward.poll() is not None:
                raise RuntimeError("see forward.log")
            time.sleep(0.1)
        else:
            raise TimeoutError("port-forward")
        c = stack.enter_context(
            httpx.Client(
                base_url="http://127.0.0.1:" + match[1],
                trust_env=False,
                timeout=160,
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=100),
            )
        )
        path, sessions = prepare(c)
        logs = spawn(["logs", "-f", "deploy/nginx", "--tail=0", "--timestamps"], "nginx.log")
        time.sleep(1)
        with ThreadPoolExecutor(52) as pool:
            jobs = [pool.submit(chat, c, path, s) for s in sessions]
            end = clock() + 50
            streams = [pool.submit(traffic, c, path, i, end, out) for i in range(12)]
            rows = [x for future in streams for x in future.result()]
            chats = [j.result() for j in jobs]
        (out / "chats.json").write_text(json.dumps(chats, indent=2))
        time.sleep(1)
        stop(logs)
    access = dict(
        re.findall(
            re.escape(path) + r'/documents\?probe=([\d-]+) HTTP/[^"]+" (\d+)',
            (out / "nginx.log").read_text(errors="replace"),
        )
    )
    failed = [r for r in rows if "error" in r]
    for r in failed:
        r["nginx"] = access.get(r["id"], "unknown")
    (out / "failures.json").write_text(json.dumps(failed, indent=2))
    times = sorted(r["ms"] for r in rows if "error" not in r)
    return dict(
        replicas=replicas,
        chats=Counter(x["state"] for x in chats),
        requests=len(rows),
        errors=len(failed),
        error_pct=100 * len(failed) / len(rows),
        ok_rps=len(times) / 50,
        p95_ms=times[math.ceil(len(times) * 0.95) - 1] if times else None,
        connects=sum(r["connect"] for r in rows),
        nginx_matched=len(access),
        failure_types=Counter(str(r.get("status", r["kind"])) for r in failed),
        failure_nginx=Counter(r["nginx"] for r in failed),
    )


def database(out):
    compose = [
        "docker",
        "compose",
        "--project-directory",
        str(ROOT),
        "-p",
        "jcp95" + uuid.uuid4().hex[:10],
        "-f",
        "docker/postgres.compose.yml",
        "-f",
        "loadtest/batch_commit.compose.yml",
    ]
    try:
        command(
            compose
            + [
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "210",
                "--no-build",
                "baseline",
                "broker",
                "postgres",
                "pgbackup",
                "probe",
            ],
            260,
        )
        for host in ("baseline", "postgres"):
            url = f"postgresql+asyncpg://jobcopilot:jobcopilot@{host}/jobcopilot"
            command(
                compose
                + [
                    "exec",
                    "-T",
                    "-w",
                    "/app/apps/api",
                    "probe",
                    "alembic",
                    "-x",
                    "dburl=" + url,
                    "upgrade",
                    "head",
                ],
                120,
            )
        with (out / "commits.jsonl").open("w") as f:
            sp.run(
                compose + ["exec", "-T", "probe", "python", "/lab.py"],
                cwd=ROOT,
                stdout=f,
                check=True,
                timeout=300,
            )
        rows = [
            json.loads(line)
            for line in (out / "commits.jsonl").read_text().splitlines()
            if line.startswith('{"host":')
        ]
        data = {r["host"]: r for r in rows if r["seconds"] == 15}
        base = data["baseline"]["p95_ms"]
        ha = data["postgres"]["p95_ms"]
        return dict(
            baseline_ms=base,
            ha_ms=ha,
            ratio=ha / base,
            within_3x=ha <= 3 * base,
            batches={k: len(v["commit_ms"]) for k, v in data.items()},
        )
    finally:
        command(compose + ["down", "-v", "--timeout", "15"], 120)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mixed-only", action="store_true", help="Skip PostgreSQL comparison")
    args = parser.parse_args()
    out = ROOT / "evals/raw" / time.strftime("retest-%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    print(out, flush=True)
    summary = {}
    steps = (mixed,) if args.mixed_only else (mixed, database)
    for step in steps:
        print(time.ctime(), step.__name__, flush=True)
        try:
            summary[step.__name__] = step(out)
        except Exception as exc:
            traceback.print_exc()
            summary[step.__name__] = {"exception": error(exc)}
        (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print("finished", summary, flush=True)
    raise SystemExit(int(any("exception" in result for result in summary.values())))
