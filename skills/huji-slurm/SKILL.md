---
name: huji-slurm
description: Submit, monitor, and debug Slurm jobs on HUJI CS phoenix cluster over persistent two-hop SSH (OTP connect, secret job.env, GPU flags, and confined log reading).
server: huji-slurm
---
# HUJI Slurm (`huji-slurm`)

Use this skill when connecting to or running jobs on the HUJI CS `phoenix` Slurm cluster.

## Connection & OTP Workflow

1. **Always check `connection_status` first.** Inspect `connected` (`up` / `down`), `work_dir`, `pinned_hosts`, `job_env`, and `last_error`.
2. **If `down`, ask the user for a fresh 6-digit OTP** (~30 s TTL) and call `connect(otp)` immediately once received. The persistent two-hop SSH session (`bava.cs.huji.ac.il` -> `phoenix-gw.cs.huji.ac.il`) remains open in memory across tool calls until `disconnect()`, a gateway redeploy/restart, or an idle drop by HUJI.
3. **Never auto-retry a failed `connect(otp)`.** Inspect `stage` (`tcp`, `host_key`, `otp`, `password`) and `auth_details` (`auth_methods_attempted`, `kbdint_challenges`, `auth_banners`), resolve any underlying issue, and ask the user for a new OTP.
4. **Disconnect cleanly** with `disconnect()` only when the session is no longer needed (`job.env` and running Slurm jobs persist on the cluster).

## Secret Job Environment (`set_job_env`)

- Right after `connect`, call `set_job_env(env)` with a `{NAME: VALUE}` mapping to store secrets (API keys, HF tokens, Weights & Biases keys) in `$HOME/.config/huji-slurm/job.env` (`0700` dir, `0600` file, outside `$HUJI_WORK_DIR`).
- Values travel over SSH stdin and are never placed in sbatch scripts, command lines, or MCPX logs.
- POSIX sbatch scripts submitted via `submit_job` automatically inject a guarded loader that sources `$HOME/.config/huji-slurm/job.env` after leading `#SBATCH` directives.
- Pass `set_job_env({})` to clear all stored variables. `connection_status` and `submit_job` report `job_env` metadata (`names`, `count`, `set_at`, `set_in_current_connection`) without values.

## Slurm Rules on HUJI `phoenix`

- Call `cluster_info()` before writing resource flags; it returns `slimits`, `nquota`, and `sinfo -o '%P %l %G'`.
- Start every `submit_job(script, name)` script with `#!/bin/bash`.
- **Never use plain `--gres=gpu:1`** — HUJI rejects it. Always specify a GPU type or group, e.g. `--gres=gpu:l40s:1` or `--gres=gg:g0:1`.
- Use `--killable --requeue` when running quota-free killable jobs.
- Place `#SBATCH --output` and `#SBATCH --error` paths inside `$HUJI_WORK_DIR/logs/` (e.g. `<work_dir>/logs/%x-%j.out`) so `read_file` can inspect them.

## Monitoring & Reading Logs

- `list_jobs()` — active and pending jobs (`squeue -u $USER`).
- `job_status(job_ids)` — accounting state via `sacct -X -P` (accepts a list or comma/whitespace-separated string).
- `read_file(path, tail_lines=100, max_bytes=1048576)` — reads files strictly confined inside `$HUJI_WORK_DIR` (relative paths resolve against `$HUJI_WORK_DIR`).
- `cancel_job(job_id)` — cancels a job via `scancel`.
