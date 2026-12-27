import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { cpus } from 'node:os';
import { setTimeout as sleep } from 'node:timers/promises';
import { parentPort, workerData } from 'node:worker_threads';

const { root, composeArgs } = workerData;
const limits = {
  interval_ms: 2000,
  host_cpu_percent: 95,
  consecutive_cpu_samples: 3,
  min_available_memory_percent: 10,
};

function command(file, args, timeout = 3000) {
  const result = spawnSync(file, args, { cwd: root, encoding: 'utf8', timeout });
  if (result.error || result.status !== 0) {
    throw new Error(result.error?.message || result.stderr?.trim() || `${file} 退出状态 ${result.status}`);
  }
  return result.stdout.trim();
}

function memoryAvailable(info) {
  const total = Number(info.match(/^MemTotal:\s+(\d+)/m)?.[1]);
  const available = Number(info.match(/^MemAvailable:\s+(\d+)/m)?.[1]);
  if (!(total > 0) || !(available >= 0 && available <= total)) throw new Error('无法读取可用内存');
  return available * 100 / total;
}

function cpuTimes() {
  let idle = 0;
  let total = 0;
  for (const { times } of cpus()) {
    idle += times.idle;
    total += times.user + times.nice + times.sys + times.idle + times.irq;
  }
  if (!total) throw new Error('无法读取主机 CPU 时间');
  return { idle, total };
}

function hostMemory() {
  if (process.platform === 'darwin') {
    const pressure = Number(command('/usr/sbin/sysctl', ['-n', 'kern.memorystatus_vm_pressure_level']));
    if (![1, 2, 4].includes(pressure)) throw new Error(`无法识别 macOS 内存压力值 ${pressure}`);
    return { host_memory_pressure: pressure };
  }
  if (process.platform === 'linux') {
    return { host_available_memory_percent: memoryAvailable(readFileSync('/proc/meminfo', 'utf8')) };
  }
  throw new Error(`暂不支持在 ${process.platform} 上读取主机内存压力`);
}

function stopForResources(reason, sample, error) {
  parentPort.postMessage({ record: 'resource_limit', reason, sample, error });
  try {
    command('docker', [...composeArgs, 'stop', '--timeout', '2', 'nginx', 'api', 'worker'], 15000);
    parentPort.postMessage({ record: 'resource_cleanup', stopped_api_and_workers: true });
  } catch (stopError) {
    parentPort.postMessage({ record: 'resource_cleanup', stopped_api_and_workers: false, error: stopError.message });
  }
}

let previous;
let highCpu = 0;
while (true) {
  let sample;
  let reason;
  try {
    const current = cpuTimes();
    const cpu = previous && current.total > previous.total
      ? 100 * (1 - (current.idle - previous.idle) / (current.total - previous.total)) : null;
    sample = {
      host_cpu_percent: cpu,
      ...hostMemory(),
      docker_available_memory_percent: memoryAvailable(command('docker', [
        ...composeArgs, 'exec', '-T', 'postgres', 'cat', '/proc/meminfo',
      ])),
    };
    highCpu = cpu >= limits.host_cpu_percent ? highCpu + 1 : 0;
    if (sample.host_memory_pressure > 1 || sample.host_available_memory_percent <= limits.min_available_memory_percent) {
      reason = 'host_memory_pressure';
    } else if (sample.docker_available_memory_percent <= limits.min_available_memory_percent) {
      reason = 'docker_memory_pressure';
    } else if (highCpu >= limits.consecutive_cpu_samples) {
      reason = 'host_cpu_pressure';
    }
    if (!reason && !previous) parentPort.postMessage({ record: 'resource_guard', limits });
    previous = current;
  } catch (error) {
    stopForResources('resource_check_failed', sample, error.message);
    break;
  }
  if (reason) {
    stopForResources(reason, sample);
    break;
  }
  parentPort.postMessage({ record: 'resource_sample', ...sample });
  await sleep(limits.interval_ms);
}
