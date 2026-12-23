# Base image trust

Base image signature verification is disabled unless `[build.base_image_trust]`
is configured. A configured policy is required, not advisory: a missing
verifier, untrusted signature, invalid policy, unavailable evidence, or
repository mismatch fails the build. Removing the table restores the existing
unverified behavior.

This is a restricted signature profile, not a general Cosign or Notation
policy engine. The checks described below do not establish compatibility with
any hosted private registry.

The policy applies to one exact canonical registry/repository, without a tag,
digest, or wildcard (for example, `docker.io/library/python`). It does not
verify local `oci:` layouts or `docker-archive:` files; those sources fail
when a registry trust policy is required.

The builder resolves a registry tag once and verifies the exact
`repository@sha256:...` subject before reading its base config or layers. For
a signed multi-platform index, it subsequently checks the selected child
descriptor's digest, size, media type, and platform. Any supplied
`Docker-Content-Digest` header must match the fetched bytes. Signatures establish
authenticity and integrity, **not freshness or rollback protection**: pin a
digest and use an independent update policy when those properties matter.

`--dry-run` validates the policy configuration but neither contacts the
registry nor verifies a signature. It is not evidence that a build is trusted.

## Cosign

Install and independently verify the Cosign executable. A keyless policy pins
both the exact certificate identity and HTTPS OIDC issuer:

```toml
[build]
base_image = "registry.example.com/team/python:stable"

[build.base_image_trust]
provider = "cosign"
repository = "registry.example.com/team/python"
identity = "release@example.com"
issuer = "https://issuer.example.com"
binary = "/path/to/cosign" # optional; defaults to cosign on PATH
```

Alternatively, replace `identity` and `issuer` with a trusted public-key file:

```toml
key = "/path/to/signing-public-key.pem"
```

The key and identity/issuer modes are mutually exclusive. Cosign claim,
transparency-log and signed-certificate-timestamp checks are not disabled.
Select the signature format with `signature_format` in the same policy table:

| Policy | Discovery | Signed claims required | Cosign versions exercised |
| --- | --- | --- | --- |
| `signature_format = "legacy"` (default) | `sha256-<digest>.sig` | Exact repository and digest | v2.6.1 and v3.1.4 |
| `signature_format = "bundle"` (since v0.9.0) | OCI 1.1 Sigstore v0.3 bundle referrers | Digest, not repository provenance | v3.1.7 |

Use the bundle policy to verify the default output of Cosign v3.1.x:

```toml
[build]
base_image = "registry.example.com/team/python:stable"

[build.base_image_trust]
provider = "cosign"
repository = "registry.example.com/team/python"
signature_format = "bundle"
key = "/path/to/signing-public-key.pem"
```

The bundle policy binds the image digest to the configured key or exact
certificate identity and issuer. It fetches evidence only from the exact policy
repository, but a default v3 bundle does **not** sign the repository name.
Cosign's local-image `docker-reference` is the layout path, not repository
provenance. Keep the legacy policy if you require a signed repository claim.
If both formats coexist, only the configured format is considered: missing,
invalid or untrusted evidence never falls back to the other format.

Optionally set `trust_root` to a trusted Sigstore trusted-root JSON file;
otherwise Cosign uses its normal trust-root configuration. The builder copies
provided trust material into a temporary directory and invokes the verifier
with an allowlisted environment: operating-system essentials plus
`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `ALL_PROXY`, `SSL_CERT_FILE` and
`SSL_CERT_DIR`. Inherited `COSIGN_*`, `SIGSTORE_*`, cloud and registry
credential variables are not passed.

pycontainer discovers the signature itself (see [Private registries](#private-registries))
and runs `cosign verify --local-image` against an isolated OCI layout. Bundle
discovery filters on `application/vnd.dev.sigstore.bundle.v0.3+json`, uses the
bounded OCI referrers API, and falls back to the `sha256-<digest>` index tag
only on an initial HTTP 404. This fallback stays within the bundle format.
The builder validates referrer manifests, subject descriptors, and bundle
blob digests and sizes before invoking Cosign. Cosign must verify a signature
bundle for the exact subject; an unrelated attestation is not a signature.
The verifier does not contact the registry; the isolated trust cache may still
need Sigstore's public trust data unless an appropriate `trust_root` is
configured. Other versions are not guaranteed compatible. On Windows, an
unqualified verifier is searched on `PATH` without implicitly searching the
current directory; use a trusted `PATH` or an explicit trusted executable path.

## Notation

The supported Notation policy pins a trust-root certificate, the exact displayed
X.509 subject, and the lowercase SHA-256 fingerprint of the signer leaf
certificate. Obtain and authenticate these values independently; do not treat
unverified registry inspection output as a trust anchor.

```toml
[build]
base_image = "registry.example.com/team/python:stable"

[build.base_image_trust]
provider = "notation"
repository = "registry.example.com/team/python"
identity = "CN=Release Signing,O=Example Corp,C=US"
signer_fingerprint = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
trust_root = "/path/to/signing-root.crt"
tsa_root = "/path/to/timestamp-root.crt" # optional; requires a valid timestamp
binary = "/path/to/notation" # optional; defaults to notation on PATH
```

The example fingerprint is a placeholder and must be replaced. The identity
must match Notation's displayed subject exactly, without an `x509.subject:`
prefix. When `tsa_root` is supplied, the isolated policy requires a verified
timestamp. An invalid or unavailable timestamp fails verification.

The implementation snapshots the single matching signature envelope into an
isolated temporary OCI layout and uses a generated **strict**, exact-scope
policy. This prevents another signature with a partially matching subject or a
`skip` policy from satisfying the pinned signer. It accepts a tagged
single-signer COSE_Sign1 or flattened single-signer JWS signature. For JWS, it
also checks that the envelope's leaf certificate matches the pinned
fingerprint before Notation verifies the signature and certificate chain.
Multi-signer envelopes (COSE_Sign, general JWS) are outside the Notary Project
signature profile and are rejected, as are arbitrary Notation policies and
plugins. pycontainer discovers signatures through the OCI referrers API, falling
back to the `sha256-<digest>` tag schema only when that API is absent (HTTP 404).
Referrer pagination is limited to 32 pages, 1,000 descriptors, and 4 MiB in
total. Continuation links and redirects must remain on the same registry,
repository and subject endpoint and retain the original `artifactType` filter;
unsupported or ambiguous links and failures on later pages fail closed.
Registry thumbprint annotations are ignored: every candidate (at most 16, 64 MiB
in total) is parsed, and exactly one envelope's leaf certificate must match
`signer_fingerprint`. A malformed candidate fails closed, even if another
signer produced it. Verification then runs offline with only operating-system
environment variables, so no registry or Notation credentials reach the
verifier. Notation v1.3.2 and its experimental OCI-layout mode have been
exercised; other versions are not guaranteed compatible.

## Registry authentication

Base pulls use registry-scoped credentials; generic `REGISTRY_TOKEN`,
`REGISTRY_USERNAME` and `REGISTRY_PASSWORD` are reserved for the destination.
See [registry authentication](AUTHENTICATION.md) for credential sources. In
required-trust mode, the client does not send credentials to a different
token-realm URL unless that exact HTTPS URL is explicitly pinned:

```toml
auth_realm = "https://auth.example.com/token"
```

This setting belongs in `[build.base_image_trust]`. Metadata authorization is
retained on same-origin redirects but not forwarded to a different origin;
token-exchange and blob-download credentials are not forwarded on redirects.
Base metadata, token-service, and blob redirect chains in required mode must
use HTTPS, even when a host is listed in `insecure_registries`. For a private
CA, configure `registry_ca_file`; this does not disable certificate validation.
Required trust cannot be combined with registry mirrors for the base registry.
Remove that mirror configuration to verify and pull directly from the registry.

## Private registries

Signature discovery uses pycontainer's own registry client, with the same
credentials, token-realm pinning and redirect rules as base-image metadata.
Signature manifests and blobs are size-bounded and digest-verified, and the
signed subject must be the verified base digest. The verifiers receive only an
isolated local OCI layout; registry credentials are never placed in their
arguments, environment or configuration. Missing, unauthorized or malformed
signature evidence fails before any base config or layer is fetched.

This has been exercised with real Cosign and Notation verifiers against real
public signatures served by a local TLS registry requiring Basic or scoped
Bearer authentication (see below). Cosign v3 bundle discovery has also been
exercised with public GHCR referrers-tag evidence. No hosted private registry
(for example ACR, ECR, GAR or GHCR with private access) has been exercised.
Hermetic tests also exercise both discovery paths through a TLS loopback registry
with a scoped Bearer challenge and synthetic credentials; verifier results in
those tests are simulated. Multi-platform tests also check destination-credential
isolation and credential-free cross-origin redirects.

## Opt-in real-provider checks

These tests contact public registries and external verification services. They
use pinned public image digests, stop before downloading base config or layers,
and include wrong-identity, wrong-key, wrong-fingerprint, wrong-timestamp, and
expired-signer rejections. Upstream availability, certificate status, and verifier versions
can change independently of this repository.

Prepare independently verified Cosign and Notation executables and these public
test materials:

| Material | Public source | SHA-256 of exercised file |
| --- | --- | --- |
| Cosign test key | [travier/cosign-test](https://raw.githubusercontent.com/travier/cosign-test/main/quay.io-travier-containers.pub) | `ca7d5482d2f46489e84eccba85043b28b49d2e770ee422d20c7601e84ca17d63` |
| Notation signing root | [Microsoft Supply Chain RSA Root CA 2022](https://www.microsoft.com/pkiops/certs/Microsoft%20Supply%20Chain%20RSA%20Root%20CA%202022.crt) | `23ffe2b8bdb9a1711515d4cffda04bc7f793d513c76c243f1020507d8669b7db` |
| Notation timestamp root | [Microsoft Root Certificate Authority 2010](https://www.microsoft.com/pki/certs/MicRooCerAut_2010-06-23.crt) | `df545bf919a2439c36983b54cdfc903dfa4f37d3996d8d84b4c31eec6f3c163e` |
| Expired Notation test signer | [Ratify verification certificate](https://ratify.dev/.well-known/pki-validation/ratify-verification.crt) | `b00f9b36efb012d0ac4f643a7ef67beab401a4fd523cc1997cf952b6a507d008` |

Verify these values against your trusted sources before use. For the negative
Cosign key test, supply a different valid public key. The following PowerShell
example runs all checks; use actual absolute paths to your verified files:

```powershell
$env:PYTHONPATH = "src"
$env:PYCONTAINER_COSIGN_BIN = "C:\verified\cosign.exe"
$env:PYCONTAINER_COSIGN_V3_BIN = "C:\verified\cosign-v3.1.7.exe"
$env:PYCONTAINER_COSIGN_TEST_KEY = "C:\verified\quay.pub"
$env:PYCONTAINER_COSIGN_WRONG_KEY = "C:\verified\other.pub"
$env:PYCONTAINER_NOTATION_BIN = "C:\verified\notation.exe"
$env:PYCONTAINER_NOTATION_ROOT = "C:\verified\signing-root.crt"
$env:PYCONTAINER_NOTATION_TSA = "C:\verified\timestamp-root.crt"
$env:PYCONTAINER_NOTATION_EXPIRED_ROOT = "C:\verified\ratify.crt"
python -m pytest tests\test_trust_real.py -q -o addopts= -m registry_integration
python -m pytest tests\test_trust_notation.py -q -o addopts= -m registry_integration
```

Each test skips if its required environment variables are absent; inspect the
test result rather than treating skipped checks as provider compatibility. The
second command signs a local test layout as JWS and exercises the real Notation
verifier with simulated registry discovery. It also checks a COSE signature
generated on 2026-11-23 using a local test TSA: its signer expired on
2026-11-23, its TSA root expires on 2036-11-20, and verification succeeds only
with the correct TSA root. The fixture contains public certificates and signed
data, not private keys. Neither local check tests remote discovery.

`test_real_verifier_with_authenticated_private_registry` copies the pinned
Quay Cosign and MCR Notation signatures into a TLS loopback registry using
synthetic Basic or scoped Bearer credentials. It then runs the real verifiers
through the builder and checks that unauthenticated reads fail and that the
verifier arguments and environment contain no credentials.

`test_real_cosign_bundle_keyless` uses the pinned GHCR Cosign v3.1.7 release
image index with its published Sigstore bundles. It verifies the configured
identity and confirms a different identity fails before any base blob is
read. The separately exercised local Distribution prototype used Cosign
v3.1.7's default Sigstore v0.3 bundle via the referrers tag and Cosign v2.6.1's
default legacy `.sig` tag, with each format verified in a local layout.

Positive verification after signer expiry is exercised only with the local
timestamped COSE fixture above. No registry-hosted signature from an expired
signer with a valid timestamp has been exercised.
