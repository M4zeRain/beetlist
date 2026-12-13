"""Registry manifest verification and candidate tag checks."""

import hashlib
import json
import re
import subprocess

from release_images import PLATFORMS


ATTESTATION = "attestation-manifest"


def fetch_manifest(reference):
    raw = subprocess.check_output(
        ["docker", "buildx", "imagetools", "inspect", "--raw", "--", reference], timeout=30
    )
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    return digest, json.loads(raw)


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
