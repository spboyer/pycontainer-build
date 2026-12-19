# Feature map

What pycontainer-build does, in the words users search for. Each row links the
guide that explains the feature and the tests that exercise it. Keep this map
current; `tests/test_feature_map.py` fails when a link stops resolving.
A feature is listed only once it has both a guide and a test.

Tests listed here are hermetic unless the guide says otherwise; they do not
prove a container starts. Runtime evidence lives in `docs/TESTING.md`.

| Feature | Guide | Tests |
|---------|-------|-------|
| Build a container image without Docker | [Your first image](quickstart.md) | [OCI layout](../tests/test_oci_layout.py) |
| Run the CLI with uv (`uvx`, `uv tool`, `uv run`) | [Run with uv](uv.md) | [uv workflow](../tests/test_uv_workflow.py) |
| Pick a base image and install dependencies | [Images and dependencies](images-and-dependencies.md) | [Base image](../tests/test_base_image.py), [lockfiles](../tests/test_lockfiles.py) |
| Build for several Python versions | [README: Python version matrix](../README.md#python-version-matrix) | [Python matrix](../tests/test_python_matrix.py) |
| Install OS packages into the image | [System packages](system-packages.md) | [System packages](../tests/test_system_packages.py) |
| Detect the web framework, entry point and port | [Framework detection](framework-detection.md) | [Framework detection](../tests/test_framework_detection.py) |
| Turn a Dockerfile into a pycontainer config | [Dockerfile import](dockerfile-import.md) | [Dockerfile import](../tests/test_dockerfile_import.py) |
| Generate or validate a config file | [Configuration templates](init-config.md), [offline config validation](validate-config.md) | [Init config](../tests/test_init_config.py), [validate config](../tests/test_validate_config.py) |
| Preview a build without writing an image | [Build preview](preview.md) | [Preview](../tests/test_preview.py) |
| Push to a registry | [Registry push](REGISTRY_PUSH.md) | [Build push](../tests/test_build_push.py), [registry client](../tests/test_registry_client.py) |
| Sign in to GHCR, ACR, Docker Hub and others | [Authentication](AUTHENTICATION.md) | [Auth](../tests/test_auth.py) |
| Tag one build several ways, including from git | [Multiple tags](multiple-tags.md) | [Multiple tags](../tests/test_multi_tags.py), [git tags](../tests/test_git_tags.py) |
| Delete or prune registry tags | [Registry cleanup](REGISTRY_CLEANUP.md) | [Registry cleanup](../tests/test_registry_cleanup.py) |
| Fast rebuilds in the inner loop | [Local development](local-development.md), [Skaffold and Tilt](skaffold-tilt.md) | [Cache](../tests/test_cache.py), [dependency cache](../tests/test_dependency_cache.py), [dev loop](../tests/test_devloop.py) |
| Split stable and frequent dependency layers | [Dependency grouping](local-development.md#grouping-dependencies) | [Grouping and history](../tests/test_dependency_groups.py), [PDM artifact caching](../tests/test_pdm_static_urls.py) |
| Add labels, health checks and image metadata | [Image metadata](metadata.md), [health checks](health-checks.md) | [Metadata](../tests/test_metadata.py), [health check](../tests/test_healthcheck.py) |
| Harden the runtime user and filesystem | [Runtime security fragments](security-fragments.md) | [Security fragments](../tests/test_security_fragments.py), [process identity](../tests/test_process_identity.py) |
| Inspect, analyze or squash image layers | [Image inspection](inspection.md), [layer squashing](layer-squashing.md) | [Layer inspection](../tests/test_layer_inspect.py), [squash](../tests/test_squash.py) |
| Debug a failing copy-only stage build | [Debugging stages](multi-stage.md#debugging-stages) | [Stage build](../tests/test_stage_build.py) |
| Validate an image offline | [Offline image validation](validation.md) | [Validate image](../tests/test_validate_image.py) |
| Run container structure tests offline | [Structure tests](structure-tests.md) | [Structure tests](../tests/test_structure_tests.py) |
| Record and check advisory listener port claims | [Listener records](validation.md#listener-records) | [Listener record](../tests/test_listener_record.py) |
| See what earlier builds produced | [Build history](build-history.md) | [Build history](../tests/test_build_history.py) |
| Verify base-image signatures before building | [Base image trust](base-image-trust.md) | [Base trust](../tests/test_base_trust.py) |
| Sign pushed images (experimental) | [Image signing](image-signing.md) | [Signing](../tests/test_signing.py) |
| Attach SBOM and SLSA provenance (experimental) | [SLSA provenance](provenance.md) | [SBOM](../tests/test_sbom.py), [provenance](../tests/test_provenance.py) |
| Fail builds on vulnerabilities (experimental) | [Vulnerability scanning](vulnerability-scanning.md) | [Scanning](../tests/test_scanning.py) |
| Push non-runnable OCI artifacts (experimental) | [OCI artifacts](oci-artifacts.md) | [Artifacts](../tests/test_artifact.py) |
| Generate Compose and Kubernetes files | [Deployment artifacts](deployment-artifacts.md) | [Deployment artifacts](../tests/test_deployment_artifacts.py) |
| Build in GitHub Actions and other CI | [GitHub Actions](github-actions.md), [GitLab](ci/gitlab.md), [Jenkins](ci/jenkins.md), [CircleCI](ci/circleci.md) | [Safe GitHub Actions workflow](../tests/test_github_actions_safe_workflow.py), [CI examples](../tests/test_ci_examples.py) |
| Validate config in pre-commit | [Pre-commit](pre-commit.md) | [Pre-commit hook](../tests/test_pre_commit_hook.py) |
