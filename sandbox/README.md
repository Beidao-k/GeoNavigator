# Sandboxed command execution

GeoNavigator disables the `exec` tool by default. When enabled, validation
commands run in a short-lived Docker or Podman container; they never fall back
to the host shell.

Build the validation image from the repository root:

```powershell
docker build -t geonavigator-sandbox:latest -f sandbox/Dockerfile .
```

Enable the backend before starting GeoNavigator:

```powershell
$env:GEOAGENT_EXEC_MODE = "container"
$env:GEOAGENT_CONTAINER_RUNTIME = "docker"
$env:GEOAGENT_SANDBOX_IMAGE = "geonavigator-sandbox:latest"
```

`GEOAGENT_CONTAINER_RUNTIME=auto` selects Docker first and Podman second.
Optional resource settings are `GEOAGENT_SANDBOX_MEMORY` (default `512m`),
`GEOAGENT_SANDBOX_CPUS` (default `1.0`), `GEOAGENT_SANDBOX_PIDS` (default
`64`), and `GEOAGENT_SANDBOX_MAX_TIMEOUT` (default `120` seconds).

Each execution uses a new container with the following controls:

- non-root user and no privilege escalation;
- all Linux capabilities dropped;
- network disabled;
- read-only container root filesystem;
- only the current task directory mounted at `/workspace`;
- bounded CPU, memory, process count, execution time, and output size;
- no credential or proxy environment variables injected;
- only `python` and `python3` commands accepted, without shell operators.

The container is removed after the command exits or times out. Docker or Podman
must already be installed and the configured image must exist locally.
