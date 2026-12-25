# BuildKit frontend contract

No BuildKit-compatible frontend or result ships in this release. Normal
pycontainer builds remain daemon-free. Multi-platform execution, native
compilation, and container runtime interoperability are out of scope. This is a
design for a possible single-platform integration, not an installation guide
or a claim of BuildKit support.

## Gateway and LLB handshake

The proposed first target is one `linux/amd64` image on a matching Linux
worker. Pin the client, daemon and frontend SDK to
[BuildKit v0.35.2](https://github.com/moby/buildkit/releases/tag/v0.35.2) for
the first integration test. This is a version assumption, not a tested minimum
or a compatibility range. The `source.ocilayout` LLB capability is
[experimental in that version](https://github.com/moby/buildkit/blob/v0.35.2/solver/pb/caps.go).

1. An opted-in caller-side adapter validates the request, snapshots the
   context, and runs the ordinary pycontainer builder against that snapshot
   to create an OCI layout in private temporary storage. The adapter exposes
   the layout as a named, session-scoped OCI content store. A versioned
   handoff binds the context and effective configuration to the expected
   platform, manifest digest and config digest. BuildKit does not run a
   Dockerfile to produce this layout.
2. The adapter requests `gateway.v0` with a digest-pinned frontend image.
   The [gateway protocol](https://github.com/moby/buildkit/blob/v0.35.2/frontend/gateway/pb/gateway.proto)
   starts with `Ping`. Require the advertised frontend-input and result-return
   capabilities and the LLB `source.ocilayout` capability, not just a matching
   version string. Use `BuildOpts` and `Inputs` to validate the options,
   session and named `context` input for this request. Reject mismatches with
   the handoff rather than silently rebuilding from another context or layout.
3. The frontend marshals a digest-pinned `llb.OCILayout` source into a
   definition, scoped to the named store in the active caller session. That
   store is registered by the client (`SolveOpt.OCIStores`), not created by
   the frontend. Call gateway `Solve` and return one result reference plus
   the verified image config in `containerimage.config` metadata. A layout
   pathname or a successful OCI build alone is not a gateway result.

This path would add a BuildKit service and a versioned adapter to the opt-in
integration. It must not introduce a daemon, SDK, or runtime dependency into
the normal pycontainer build.

## Inputs and rejections

| Gateway request | Proposed pycontainer mapping |
| --- | --- |
| Named `context` input | The adapter passes the same caller-supplied local snapshot as both the named input and the builder's `context_dir`. Configuration and file references stay inside that snapshot. |
| Build definition | Use one context-relative `pycontainer.toml` or `[tool.pycontainer]` in `pyproject.toml`. The first subset packages context files over a digest-pinned base and applies image metadata such as `workdir`, `entrypoint`, `cmd`, `env`, and `labels`. It does not evaluate a Dockerfile. [Dockerfile import](dockerfile-import.md) is a separate, explicit conversion step. |
| `build-arg:<KEY>` | Override only a declared `build_args` key, using pycontainer's existing resolution and validation. Build args are non-secret; reject undeclared keys. |
| `target` | Omitted or `final` selects the one output image. Named build stages and `copy_from` are not supported in the first subset. |
| `platform` | Omitted defaults to `linux/amd64`. Reject any other platform, platform list, or mismatched worker. |
| Output | The adapter supports only a local OCI export. The caller owns its destination; a tag or request option cannot trigger a registry push. |

Reject options and config fields outside the supported subset before building.
That includes Dockerfile paths or syntax directives, `RUN`, dependency
installation, remote or additional contexts, cache import/export options,
SSH or secret mounts, network or privilege entitlements, and push, signing
or publication requests. Do not translate, drop, or fall back on unsupported
options. These are proposed adapter inputs, not new pycontainer CLI flags.

## Result transfer and identity

Validate the source layout's platform, manifest, config and layer
descriptors before registering its store. Read blobs by digest, not by tag
or a host path supplied to the frontend. The adapter exports the gateway
reference with BuildKit's OCI exporter into temporary storage, with fixed
OCI media type and compression settings and no inline cache or attestations.
It verifies the exported layout before making it available at the requested
destination.

Record the source platform manifest and config digests and the corresponding
exported digests. With the same inputs, pinned base, tool versions, and
reproducibility and exporter settings, each producer's digest should be stable
across repeated runs. Do not assume the two producers have the same digest:
compression, serialization, and metadata can change the manifest identity.
Check the exported config and ordered DiffIDs against the source filesystem
and configuration; fail if the expected image contents or runtime metadata
change. A request for exact digest preservation fails on mismatch.

[Pycontainer provenance](provenance.md) claims are scoped to their original
subject name and digest. Keep any original statement with that subject. If
BuildKit produces a different digest, record the mapping, not a claim that the
original statement attests the export. The initial path does not emit or
publish attestations for the exported image.

## Trust and failures

The caller trusts the pinned frontend, adapter and configured worker. Do not
let project configuration select the frontend, worker, session store or
exporter. Treat context and config as untrusted data. Use only the supplied
context and the session's read-only result blobs; do not mount the host
filesystem, forward credentials, or grant privileged execution. Enforce
[base-image trust](base-image-trust.md) in the ordinary builder before
handoff; never use BuildKit to bypass that policy or resolve a different base.

If the base pull needs registry authentication, use the builder's existing
registry-scoped credential mechanism in the caller-side build. Do not send
credentials through frontend options, LLB, environment substitutions, labels,
build arguments, logs, provenance or the OCI store. Do not support secret or
SSH mounts in this subset. The frontend cannot fetch arbitrary images, push,
tag, sign or publish.

Report the failing phase (request, base verification, gateway negotiation,
solve, or export verification) without dumping raw arguments, headers or
credentials. Reject missing capabilities, inaccessible stores, incomplete
layouts and digest or platform mismatches. On failure or cancellation, release
temporary material and expose no successful result or partial export. A
publication request is an error, not permission to switch exporters.

## Opt-in verification before shipping

- Use fixture cases for option mapping, unsupported inputs, missing
  capabilities, unreadable or unauthorized content, corrupted digests,
  cancellation, and export failures. Assert no result and no secret-bearing
  diagnostics on failures.
- In a separate, explicitly enabled job, use the pinned BuildKit client,
  daemon and compatible worker. Produce a synthetic application layout with
  the daemon-free builder. Prove the session-scoped store can be imported
  without a registry round trip, that `Solve` returns a reference, and that
  the OCI exporter produces a result the caller can inspect. Verify config,
  layer order, DiffIDs, and provenance subject linkage. Repeat the same build
  to compare both the source and exported identities.
- Run the ordinary builder with no BuildKit service to confirm it remains
  independent. Gateway/export tests prove protocol interoperability only
  for that pinned configuration; they do not prove runtime execution or
  support for another platform or BuildKit release.
