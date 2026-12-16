"""Poetry plugin implementation for pycontainer-build."""

from cleo.helpers import option
from poetry.console.commands.command import Command
from poetry.plugins.application_plugin import ApplicationPlugin


class ContainerBuildCommand(Command):
    """Build a container image from the Poetry project."""

    name = "build-container"
    description = "Build an OCI container image using pycontainer-build"
    
    options = [
        option("tag", "t", "Container image tag", flag=False, default=None),
        option("base-image", "b", "Base container image", flag=False, default=None),
        option("registry", "r", "Container registry URL", flag=False, default=None),
        option("push", "p", "Push image to registry", flag=True),
        option("include-deps", "d", "Include Poetry dependencies", flag=True),
        option("no-include-deps", None, "Exclude Poetry dependencies", flag=True),
        option("sbom", "s", "Generate SBOM (spdx or cyclonedx)", flag=False, default=None),
        option("dry-run", None, "Show what would be built without building", flag=True),
        option(
            "image-user",
            None,
            "OCI image User (user, uid, user:group, uid:gid, uid:group or user:gid; empty inherits the base)",
            flag=False,
            default=None,
        ),
    ]

    def handle(self) -> int:
        """Handle the build-container command."""
        try:
            # Import pycontainer-build
            from pycontainer.config import BuildConfig
            from pycontainer.builder import ImageBuilder
        except ImportError:
            self.line_error(
                "<error>pycontainer-build is not installed. "
                "Install it into Poetry's environment; until the core package "
                "is published, follow the source-install instructions in the "
                "pycontainer-build repository.</error>"
            )
            return 1

        # Get Poetry project
        poetry = self.poetry
        package = poetry.package
        
        # Read configuration from pyproject.toml [tool.pycontainer]
        pyproject = poetry.pyproject
        tool_config = pyproject.data.get("tool", {}).get("pycontainer", {})
        for key in tool_config:
            if key.replace("-", "_") == "allow_pdm_filename_only":
                self.line_error(
                    f"<error>[tool.pycontainer].{key} was removed; remove it and "
                    "relock PDM projects with `pdm lock -S static_urls`.</error>"
                )
                return 1
        
        # Determine tag
        tag = self.option("tag")
        if not tag:
            tag = tool_config.get("tag")
        if not tag:
            name = package.name
            version = str(package.version)
            tag = f"{name}:{version}"
        
        # Build configuration
        if self.io.input.has_parameter_option("--base-image"):
            base_image = self.option("base-image")
        else:
            base_image = tool_config.get(
                "base_image", self.option("base-image") or "python:3.11-slim"
            )
        registry = self.option("registry") or tool_config.get("registry")
        if self.io.input.has_parameter_option("--push"):
            push = self.option("push")
        else:
            push = tool_config.get("push", False)
        if self.io.input.has_parameter_option("--no-include-deps"):
            include_deps = False
        elif self.io.input.has_parameter_option("--include-deps"):
            include_deps = True
        else:
            include_deps = tool_config.get("include_deps", True)
        sbom = self.option("sbom") or tool_config.get("sbom")
        verbose = self.io.is_verbose() or tool_config.get("verbose", False)
        if self.io.input.has_parameter_option("--dry-run"):
            dry_run = self.option("dry-run")
        else:
            dry_run = tool_config.get("dry_run", False)
        if self.io.input.has_parameter_option("--no-cache"):
            no_cache = self.option("no-cache")
        else:
            no_cache = tool_config.get("no_cache", False)
        if self.io.input.has_parameter_option("--image-user"):
            user = self.option("image-user")
        else:
            user = tool_config.get("user")
        
        # Get environment variables from config
        env = dict(tool_config.get("env", {}))
        labels = dict(tool_config.get("labels", {}))
        
        # Add Poetry metadata to labels
        labels.update({
            "org.opencontainers.image.title": package.name,
            "org.opencontainers.image.version": str(package.version),
            "org.opencontainers.image.description": package.description or "",
        })
        if package.authors:
            authors = ", ".join(str(a) for a in package.authors)
            labels["org.opencontainers.image.authors"] = authors
        
        # Get project path
        project_path = poetry.file.path.parent
        
        self.line(f"<info>Building container image for {package.name} v{package.version}</info>")
        if verbose:
            self.line(f"  Tag: {tag}")
            self.line(f"  Base image: {base_image}")
            self.line(f"  Context: {project_path}")
            self.line(f"  Include deps: {include_deps}")
            if push:
                self.line(f"  Push: {registry or 'default registry'}")
        
        # Create build configuration
        config = BuildConfig(
            tag=tag,
            context_dir=str(project_path),
            base_image=base_image,
            include_deps=include_deps,
            generate_sbom=sbom or False,
            env=env,
            labels=labels,
            user=user,
            verbose=verbose,
            dry_run=dry_run,
            use_cache=not no_cache,
        )
        
        # Build the image
        try:
            builder = ImageBuilder(config)
            result = builder.build()
            
            self.line("<info>✓ Container image built successfully</info>")
            if verbose:
                self.line(f"  Output: {result or 'dist/image/'}")
            
            # Push if requested
            if push:
                self.line("<info>Pushing image to registry...</info>")
                builder.push(registry_url=registry)
                self.line("<info>✓ Image pushed successfully</info>")
            
            return 0
            
        except Exception as e:
            self.line_error(f"<error>Build failed: {e}</error>")
            if verbose:
                import traceback
                self.line_error(traceback.format_exc())
            return 1


class PycontainerPlugin(ApplicationPlugin):
    """Poetry plugin for pycontainer-build integration."""

    def activate(self, application):
        """Activate the plugin by registering commands."""
        application.command_loader.register_factory("build-container", ContainerBuildCommand)
