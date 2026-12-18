# Structure tests

`pycontainer test` runs [container-structure-test](https://github.com/GoogleContainerTools/container-structure-test)
(CST) style checks against an OCI layout offline. It needs no container
runtime, daemon or registry. Every blob the selected image can reach is
verified first. The image's layers are then merged once, applying whiteouts,
opaque directories and hardlinks, and every test reads that merged view.
Nothing is extracted to the host, and config paths are never resolved against
the host filesystem.

```bash
pycontainer test --config examples/structure-tests/tests.json
pycontainer test --config tests.json --config tests.yaml --output dist/image --tag myapp:latest
pycontainer test --config tests.json --platform linux/arm64 --format json
```

`--config` can be repeated; the tests in each file run in order. `--output`
defaults to `dist/image`. Image selection with `--tag` and `--platform` works
exactly as it does for [`pycontainer validate image`](validation.md).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Every test passed. |
| 1 | One or more tests failed. |
| 2 | A usage, config, layout or integrity error occurred, such as an unsupported test type, a missing image or a corrupt blob. |

## Supported tests

Configs must set `schemaVersion: "2.0.0"`; any other value is a config error.
Only tests that need no running container are supported:

| Section | Fields |
|---|---|
| `metadataTest` | `env` and `labels` (`key`, `value`, `isRegex`), `entrypoint`, `cmd`, `workdir`, `user`, `exposedPorts`, `unexposedPorts` |
| `fileExistenceTests` | `name`, `path`, `shouldExist` (required), `permissions`, `uid`, `gid`, `isExecutableBy` (`owner`, `group`, `other` or `any`) |
| `fileContentTests` | `name`, `path`, `expectedContents`, `excludedContents` |

`commandTests` and `licenseTests` are rejected with a config error that names
the tests. Command tests need a container runtime and are not supported
offline. Any unknown top-level key or unknown field in a test is also an
error. Nothing is skipped silently.

Behavior notes:

- **Paths** must be absolute image paths. They are normalized without
  touching the image (`/usr/./bin/../bin` is `/usr/bin`). A `..` that climbs
  above `/` is an error, and so is a NUL byte.
- **Existence** uses lstat semantics. A symlink is checked as the link itself,
  so it exists even when its target does not. `permissions` uses Go's
  `os.FileMode` form that CST prints, including the type character, for
  example `-rwxr-xr-x`, `drwxr-xr-x`, `Lrwxrwxrwx` or `urwxr-xr-x` for setuid.
  Directories that are only implied by deeper paths have no recorded mode, so
  a `permissions` check on them fails. `permissions`, `uid`, `gid` and
  `isExecutableBy` cannot be combined with `shouldExist: false`.
- **Content** follows symlinks inside the image, up to 40 hops. A loop, or a
  link that climbs above `/`, fails the test. Files larger than 16 MiB fail
  rather than being truncated. Content is decoded as UTF-8; undecodable bytes
  are kept as escapes.
- **Metadata**: `entrypoint` and `cmd` compare the whole list, and a missing
  value counts as `[]`. A port without a protocol, such as `"8080"`, matches
  any protocol. `"8080/udp"` must match exactly.

## Regular expressions

`expectedContents`, `excludedContents` and `isRegex` values run with Python's
[`re`](https://docs.python.org/3/library/re.html) module using `re.search`, not
Go's RE2 as in CST. Most patterns behave the same. `^` and `$` match only at
the start and end of the file unless you add `(?m)`. Python's backtracking
engine can be slow on pathological patterns, so only run configs you trust.

## Config files

JSON configs need no extra packages. Duplicate keys are rejected.

```json
{
  "schemaVersion": "2.0.0",
  "metadataTest": {
    "workdir": "/app",
    "exposedPorts": ["8000"],
    "unexposedPorts": ["22"],
    "labels": [
      {"key": "org.opencontainers.image.version", "value": "^[0-9]+\\.[0-9]+\\.[0-9]+$", "isRegex": true}
    ]
  },
  "fileExistenceTests": [
    {"name": "application module", "path": "/app/app/main.py", "shouldExist": true,
     "permissions": "-rw-r--r--", "uid": 0, "gid": 0},
    {"name": "no pip cache", "path": "/root/.cache/pip", "shouldExist": false}
  ],
  "fileContentTests": [
    {"name": "FastAPI application", "path": "/app/app/main.py",
     "expectedContents": ["app = FastAPI\\("], "excludedContents": ["debug\\s*=\\s*True"]}
  ]
}
```

The complete file is [`examples/structure-tests/tests.json`](../examples/structure-tests/tests.json).

YAML configs (`.yaml` or `.yml`) need PyYAML, which `pycontainer-build` does
not install by default:

```bash
pip install "pycontainer-build[yaml]"
```

```yaml
schemaVersion: "2.0.0"
metadataTest:
  workdir: /app
fileExistenceTests:
  - name: application module
    path: /app/app/main.py
    shouldExist: true
    permissions: "-rw-r--r--"
fileContentTests:
  - name: FastAPI application
    path: /app/app/main.py
    expectedContents: ['app = FastAPI\(']
```

YAML is loaded so that it yields the same plain mappings, lists and scalars as
JSON. Duplicate keys, anchors, aliases, merge keys and explicit tags are
rejected, as are values JSON cannot hold, such as unquoted dates. Without PyYAML
a YAML config fails with exit code 2 and the install hint above.

## Limits

| Limit | Value |
|---|---|
| Config file size | 1 MiB |
| Tests per config | 1,000 (`metadataTest` counts as one) |
| Regular expression length | 1,024 characters |
| File content read per test | 16 MiB |

The layer-merge limits from [image inspection](inspection.md) also apply.

## Limitations

- No `commandTests`, `licenseTests`, `globalEnvVars` or `setup`/`teardown`:
  anything that needs to run the image is out of scope.
- Regular expressions use Python `re` semantics rather than Go RE2.
- Results reflect the stored layers only. Runtime mounts, entrypoint side
  effects and user namespace remapping are not visible.
