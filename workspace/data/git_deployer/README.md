# Git Deployer data

Deployments made by the Git Deployer Agent (`agents/git_deployer_agent.json`,
`tools/git_deployer.py`, app `apps/git_deployer/`) are recorded at runtime in
`deployments.json` in this folder: name, repo URL (credential-free), path,
entry point, port, pid, status and log path. **No secrets are stored here** —
no tokens, passwords or API keys, ever.

## Token gate (required)

Cloning and running a repository executes its code on the host, so the git
deployer — like the Web IDE terminal and Apps Import — is **owner/token-gated
and disabled by default**:

- The server operator sets `AGENTBENCH_OWNER_TOKEN` (or
  `AGENTBENCH_WEB_IDE_TOKEN`) in the server environment. When neither is set,
  the `git_deployer` tool refuses every action and the deploy endpoints must
  refuse too.
- The token lives only in the server environment. It is never committed,
  never stored in this folder, never typed into chat, and never collected by
  the `git_deployer` app page.
- Repo URLs must be `https://` with no embedded credentials; private-repo
  access, if ever needed, goes through the operator's own git credential
  setup on the host, not through Agent Bench.
- Child app processes are started with the token variables stripped from
  their environment.

A deployment is only reported as running when its process is alive **and**
its port answers; otherwise the real state (starting / waiting on a setup
screen / failed, with the log tail) is reported instead.
