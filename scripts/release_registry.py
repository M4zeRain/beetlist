"""Registry manifest verification and candidate tag checks."""

from functools import lru_cache
import hashlib
from http.client import HTTPSConnection
import json
import re
import subprocess
from urllib.parse import urlencode

from release_images import PLATFORMS


ATTESTATION = "attestation-manifest"
GHCR_HOST = "ghcr.io"
REGISTRY_RESPONSE_LIMIT = 4 * 1024 * 1024
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
GHCR_REFERENCE = re.compile(
    r"ghcr\.io/(?P<repository>[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)+)"
    r"(?::(?P<tag>[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127})|@(?P<digest>sha256:[a-f0-9]{64}))"
)


def fetch_manifest(reference):
    raw = subprocess.check_output(
        ["docker", "buildx", "imagetools", "inspect", "--raw", "--", reference], timeout=30
    )
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    return digest, json.loads(raw)


def read_ghcr(path, headers):
    connection = HTTPSConnection(GHCR_HOST, timeout=30)
    try:
        connection.request("GET", path, headers={"User-Agent": "BeetList release verification", **headers})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"GHCR returned HTTP {response.status} for {path}")
        content = response.read(REGISTRY_RESPONSE_LIMIT + 1)
        if len(content) > REGISTRY_RESPONSE_LIMIT:
            raise ValueError(f"GHCR response is too large for {path}")
        return content
    finally:
        connection.close()


@lru_cache(maxsize=2)
def ghcr_pull_token(repository):
    params = urlencode({"service": GHCR_HOST, "scope": f"repository:{repository}:pull"})
    payload = json.loads(read_ghcr(f"/token?{params}", {"Accept": "application/json"}))
    token = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token):
        raise ValueError(f"GHCR did not issue an anonymous pull token for {repository}")
    return token


def fetch_public_ghcr_manifest(reference):
    parts = GHCR_REFERENCE.fullmatch(reference)
    if parts is None:
        raise ValueError("Anonymous verification requires a tagged or digest-pinned ghcr.io image reference")
    repository = parts["repository"]
    selector = parts["tag"] or parts["digest"]
    raw = read_ghcr(f"/v2/{repository}/manifests/{selector}", {
        "Accept": MANIFEST_TYPES,
        "Authorization": f"Bearer {ghcr_pull_token(repository)}",
    })
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise ValueError(f"GHCR did not return a manifest object for {reference}")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}", manifest


def platform_manifests(index, reference):
    manifests = {}
    for entry in index.get("manifests", []):
        platform = entry.get("platform", {})
        name = f"{platform.get('os')}/{platform.get('architecture')}"
        if name == "unknown/unknown" and entry.get("annotations", {}).get("vnd.docker.reference.type") == ATTESTATION:
            continue
        if name not in PLATFORMS or name in manifests:
            raise ValueError(f"Unexpected or duplicate platform {name} in {reference}")
        manifests[name] = entry["digest"]
    if set(manifests) != set(PLATFORMS):
        raise ValueError(f"Expected Linux AMD64 and ARM64 manifests in {reference}")
    return manifests


def verify_tag(reference, target, expected, fetch=fetch_manifest):
    repository, separator, tag = reference.rpartition(":")
    if not separator or not repository or "@" in reference or not re.fullmatch(r"[\w][\w.-]{0,127}", tag, re.ASCII):
        raise ValueError(f"Use a tagged image reference for {target}")
    index_digest, index = fetch(reference)
    manifests = platform_manifests(index, reference)
    verified = []
    for platform, digest in sorted(manifests.items()):
        image = expected[target, platform]
        if digest != image["manifest_digest"]:
            raise ValueError(f"{reference} {platform} manifest differs from the rehearsal")
        fetched_digest, manifest = fetch(f"{repository}@{digest}")
        if fetched_digest != digest or manifest.get("config", {}).get("digest") != image["image_id"]:
            raise ValueError(f"{reference} {platform} does not describe the rehearsed image")
        verified.append({"platform": platform, "manifest_digest": digest, "image_id": image["image_id"]})
    return {
        "target": target,
        "tag": reference,
        "reference": f"{repository}@{index_digest}",
        "images": verified,
    }


def resolve_tag(reference, options):
    result = subprocess.run(["oras", "resolve", *options, reference], capture_output=True, text=True, timeout=30)
    if result.returncode:
        error = result.stderr.strip()
        if error.endswith(f"{reference}: not found"):
            return None
        raise ValueError(f"Cannot resolve {reference}: {error}")
    digest = result.stdout.strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"Invalid registry digest for {reference}: {digest}")
    return digest


def existing_tag(reference, expected_digest, options):
    existing = resolve_tag(reference, options)
    if existing is not None and existing != expected_digest:
        raise ValueError(f"{reference} already points to {existing}. Expected {expected_digest}.")
    return existing is not None


def candidate_tag(revision):
    return f"candidate-{revision[:12]}"


def validate_repository_prefix(prefix, plain_http):
    registry, separator, repository = prefix.partition("/")
    if not separator or not repository or prefix.startswith("-") or re.search(r"[\s@]", prefix) or ":" in repository:
        raise ValueError("Use a registry and untagged repository prefix")
    if plain_http and not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]+)?", registry):
        raise ValueError("Plain HTTP is available for loopback registries")
