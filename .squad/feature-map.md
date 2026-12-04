# Feature Map

Start with the relevant feature, then follow its implementation and tests. The
map is a navigation aid, not a substitute for checking current behavior.

| Feature | Implementation | Starting tests |
|---------|----------------|----------------|
| CLI and configuration | `src/pycontainer/cli.py`, `src/pycontainer/config.py`, `src/pycontainer/config_loader.py` | `tests/test_cli_config.py`, `tests/test_validate_config.py` |
| Image builds and OCI layers | `src/pycontainer/builder.py`, `src/pycontainer/oci.py`, `src/pycontainer/squash.py` | `tests/test_oci_layout.py`, `tests/test_build_publication.py` |
| Python dependencies and locks | `src/pycontainer/dependencies.py`, `src/pycontainer/lockfiles.py`, `src/pycontainer/python_matrix.py` | `tests/test_dependency_staging.py`, `tests/test_dependency_groups.py` |
| Registry and authentication | `src/pycontainer/registry_client.py`, `src/pycontainer/auth.py`, `src/pycontainer/registry_cleanup.py` | `tests/test_registry_client.py`, `tests/test_registry_cleanup.py` |
| Caching and development loop | `src/pycontainer/cache.py`, `src/pycontainer/remote_cache.py`, `src/pycontainer/devloop.py` | `tests/test_cache.py`, `tests/test_remote_cache.py` |
| Image trust and supply chain | `src/pycontainer/signing.py`, `src/pycontainer/sbom.py`, `src/pycontainer/scanning.py`, `src/pycontainer/security.py` | `tests/` matching the changed capability |
| Deployment and integrations | `src/pycontainer/deployment.py`, `plugins/` | `tests/test_deployment_artifacts.py`, each plugin's tests |
| Documentation and website | `README.md`, `docs/`, `website/site.config.mjs` | `tests/test_repository_docs.py`, `website/README.md` |
| CI and release | `.github/workflows/tests.yml`, `.github/workflows/release.yml`, `pyproject.toml` | `tests/` matching the changed workflow or tool |

For product and growth work, Frigg starts with `README.md`, `docs/quickstart.md`,
and current issues and discussions, then uses the relevant feature row to verify
claims against implementation and tests.
