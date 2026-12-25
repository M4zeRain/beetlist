# Release packaging

The [starter](getting-started.md) and [full deployment](deployment.md) support both local builds and versioned images. This guide records the packaging decisions and checks for the first public release.

## Versioning

BeetList uses [Semantic Versioning](https://semver.org/). One version ties together the Git tag, GitHub release, runtime and dashboard image tags, and the source and notices attached to that release. For example, GitHub release `v0.1.1` ships both `beetlist-runtime:v0.1.1` and `beetlist-dashboard:v0.1.1` from the exact commit tagged in Git.

| Change | Next version |
| --- | --- |
| Compatible bug fix or dependency update | Patch, such as `v0.1.1` |
| New feature, or a breaking change during `0.x` development | Minor, such as `v0.2.0`. Explain any upgrade steps in the release notes. |
| First stable compatibility commitment | `v1.0.0` |
| Breaking change after `v1.0.0` | Major, such as `v2.0.0` |
| Public release candidate | `v0.2.0-rc.1`, then `-rc.2` if needed. Mark the matching GitHub release as a prerelease. |

Use the documented Compose settings, persistent state and library paths, CLI, and public integrations when assessing compatibility. Changes limited to development or CI tooling can ship on `main` and wait for the next product release.

Keep published version tags fixed and issue a new version for updated content. `candidate-<commit>` tags identify rehearsed builds for review. Release notes list the version tags and immutable image digests so both images can be pinned together. BeetList publishes explicit versions and prereleases, with no floating `latest` tag.

## What goes into each image

| Image target | Dependencies and packaging |
| --- | --- |
| `runtime` | Python and beets 2.14.1, installed with pip. Retain the beets copyright and MIT license text. Inventory and check the bundled extras, dependencies, and base image separately. This image also installs Debian's FFmpeg and its libraries for audio checks. Retain their copyright files and include their exact source packages. [beets 2.14.1 license](https://github.com/beetbox/beets/blob/v2.14.1/LICENSE) |
| `dashboard` | The same Python base without FFmpeg, plus Django, Django Axes, and Gunicorn. Include these packages in its dependency inventory and verify the favicon, status page, and templates on a clean build. |
| `downloader` | A small BeetList worker on top of the pinned Mornye-Python image. The source license at the pinned revision is MIT. Check the notices and redistribution terms for components in the inherited image as well. [Mornye-Python source license](https://raw.githubusercontent.com/mornyeapp/Mornye-Python/ed1c858/LICENSE) |

Keep the provider bundles as operator-supplied mounts for the initial release. The upstream registry declares LGPL-3.0-only terms and says third-party components keep their own notices. At the pinned hashes, the TIDAL, Qobuz, Deezer, and Amazon archives contain `LICENSE`, `COPYING`, and `NOTICE`. The pinned `utilities.sflx` contains none of those files and its manifest has no license field. Clarify the terms for that specific artifact before bundling or mirroring it. [Mornye extension registry and licensing](https://github.com/mornyeapp/Mornye-Extension#license)

YTPTube is an optional external service. BeetList connects to its API. Users deploy it separately, or with `compose.ytptube.yaml`, which pulls the official image. BeetList doesn’t redistribute it. [YTPTube](https://github.com/arabcoders/ytptube)

## Verify the images before publishing

The runtime, dashboard, and headless downloader candidate share a Python 3.12 slim Debian Trixie base pinned by its multi-platform index digest. When updating that pin, run the release checks on AMD64 and ARM64 and review the new dependency inventories. [Python official Docker image](https://hub.docker.com/_/python)

The runtime and dashboard builds use [constraints-release.txt](../constraints-release.txt) to pin direct and transitive Python package versions. The initial pins come from matching AMD64 and ARM64 inventories. Update the constraints when refreshing those dependencies, then run both architecture checks and compare the resulting inventories.

The Mornye base is pinned to the upstream image index for source revision `ed1c858`. Its AMD64 entry is the same image previously pinned directly in BeetList. The index also provides an ARM64 entry. Registry metadata confirms the architectures of the upstream images. Verify a fresh BeetList build and worker smoke check on each architecture before advertising support. [Mornye image registry](https://github.com/mornyeapp/Mornye-Python/pkgs/container/mornye-python)

Run the build-only checks on a Docker host with Bash:

```bash
bash scripts/check-release-images.sh
```

The script builds from the committed `HEAD` tree and labels each rehearsal image with its full Git commit in `org.opencontainers.image.revision`. Commit any changes you want included before running it.

The [Release build check workflow](../.github/workflows/release-build-check.yml) defaults to AMD64. To rehearse ARM64, dispatch it manually and select `arm64` under **Native Linux architecture to rehearse**. The workflow uses a native GitHub-hosted runner for the selected architecture and verifies that all three built images have the expected platform. [GitHub-hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)

To test another Mornye version, enter its image under **Mornye image to build the downloader with**, or set `BEETLIST_MORNYE_IMAGE` for the script. The check fails if that version lacks something that BeetList needs. Do this before you change the pinned version in the `Dockerfile`.

The workflow builds all three targets by default. It runs the core and dashboard suites in isolated containers, verifies the dashboard favicon and worker socket, and runs the beets smoke test with synthetic audio. It also runs the starter from a temporary directory containing the Compose file and example settings. That check uses the built runtime image to index a synthetic track and export an M3U8 with the starter’s default mounts. It runs offline with fixture metadata. The images use local rehearsal tags.

For the first library-only release, select **Rehearse the runtime and dashboard release without a downloader image** when dispatching the workflow. That run builds, pushes, pulls, and inventories the two release images. The headless candidate has its own rehearsal option.

After the workflow passes, download **release-image-inventory** from the run summary. Each JSON file records the source commit, image ID and platform, installed Python distributions and their declared licenses, Debian binary and source package versions, and the paths of license or copyright files found in the image. To collect the same inventory locally, run `BEETLIST_INVENTORY_DIR=/path/to/inventory bash scripts/check-release-images.sh`.

The Python inventory also records paths and SHA-256 hashes of installed ELF shared objects. It identifies Python extensions by their ABI suffix and lists the other shared libraries for separate review. Compare both architectures. Match each bundled library with its upstream source and license, and check extension build records for statically included code.

The **release-image-notices** artifact contains one notice archive per tested image and platform. Each archive includes its inventory and copies the identified notice files from that exact image. It also collects the Python standard library license and Debian common license texts where present. Keep the archives with the release inventory for review. Review source availability and any notices the package metadata omits before distributing the images. [Debian copyright files](https://www.debian.org/doc/debian-policy/ch-docs.html#copyright-information) · [GPLv3 distribution terms](https://gcc.gnu.org/onlinedocs/libstdc%2B%2B/manual/appendix_gpl.html)

Use the inventory to locate and review the notices for redistribution. Check components installed outside Python or Debian package metadata separately. For dependencies that provide no license metadata or file, look up the terms for the exact version before publishing.

### Locate corresponding source

Download the runtime and dashboard inventories from both architecture runs for the same release commit. Keep them in separate directories and run the source lookup from a checkout.

```bash
python3 scripts/release-source-manifest.py inventories/{amd64,arm64}/{runtime,dashboard}.json \
  > release-source-manifest.json
```

The manifest records the image IDs and the exact source versions, file URLs, and hashes reported by PyPI and Debian Snapshot. It also lists the CPython release source URL. The command exits with a failure if an upstream package lookup has no files or cannot be resolved and keeps those records in its output for review. Review sources outside the package inventories too, and make the required source and build instructions available alongside the released images. [PyPI release metadata](https://docs.pypi.org/api/json/#get-a-release) · [Debian Snapshot](https://snapshot.debian.org/) · [GPLv3 distribution terms](https://gcc.gnu.org/onlinedocs/libstdc%2B%2B/manual/appendix_gpl.html)

To stage the files locally, use the SHA-256 listed for the XZ source tarball on the official CPython release page. Set `CPYTHON_VERSION` and `CPYTHON_SHA256` for the interpreter listed in your manifest. Run the fetcher in a dedicated output directory. [Python source releases](https://www.python.org/downloads/source/)

```bash
python3 scripts/fetch-release-sources.py release-source-manifest.json release-sources \
  --cpython-sha256 "$CPYTHON_VERSION=$CPYTHON_SHA256"
( cd release-sources && sha256sum --check SHA256SUMS )
```

The fetcher checks the upstream hashes, rechecks existing files on retry, and writes a SHA-256 index for the staged copies. Use the resulting directory as the starting point for the release source bundle. Include the exact BeetList source and Docker build instructions and review native libraries bundled inside Python wheels.

### Findings from the first AMD64 inventory

- The runtime and dashboard include the beets 2.14.1 MIT license. All three images include Mutagen 1.48.1 and its GPL-2.0-or-later license file. BeetList imports Mutagen directly. Review that dependency when choosing BeetList’s own license and preparing the source for distribution. [Mutagen 1.48.1](https://pypi.org/project/mutagen/1.48.1/)
- The downloader includes Mornye’s MIT license and a license file for `pydoll-python` 2.27.0. Pydoll’s license declaration is absent from the installed metadata. The upstream release identifies it as MIT. [Pydoll 2.27.0](https://pypi.org/project/pydoll-python/2.27.0/)
- The inherited downloader also contains `proxy_tools` 0.1.0. Its installed metadata declares MIT and the inventory found no license file. The upstream repository has a BSD license file, and the license for the exact PyPI release remains the subject of an open upstream issue. Resolve the discrepancy or review a downloader base without this dependency before distributing the worker publicly. [PyPI release](https://pypi.org/project/proxy_tools/0.1.0/) · [Upstream license file](https://github.com/jtushman/proxy_tools/blob/master/LICENSE.txt) · [License clarification issue](https://github.com/jtushman/proxy_tools/issues/2)
- The downloader includes Debian’s FFmpeg `7:7.1.5-0+deb13u1`, Chromium, Xvfb, and noVNC, with package copyright files. Use the exact source package versions and applicable terms when preparing corresponding source and notices for the final binaries. Re-run the inventory on the release candidate because these versions can change between builds. [Debian FFmpeg source package](https://packages.debian.org/source/trixie/ffmpeg) · [FFmpeg redistribution guidance](https://ffmpeg.org/legal.html)

### Test the headless downloader candidate

The offline AMD64 rehearsal passed after removing `pywebview` and `proxy_tools` from a disposable container made from the inherited image. The `downloader-headless` target now builds a candidate from a clean Debian-based Python image and the same pinned Mornye source. It removes the desktop dependency from the wheel metadata before installation. It includes Chromium, Xvfb, Node.js, and the audio tools used by the worker.

Start **Release build check** manually and select **Build and rehearse the headless downloader candidate**. This builds the candidate in place of the inherited worker for that run and inventories it as `downloader.json`. The rehearsal checks the worker socket, the absence of both desktop packages, and a fixture FLAC through Mornye’s JSON CLI. Run a real provider pilot with operator-supplied bundles before using this target for a live deployment.

For the next Mornye-Python upgrade rehearsal, test `v2.3.6` on AMD64 and ARM64. Verify the JSON output, FLAC staging, and provider error reporting. Measure how its provider cooldown interacts with BeetList’s per-track CLI invocation and worker timeout before updating the pins. [Mornye-Python v2.3.6](https://github.com/mornyeapp/Mornye-Python/releases/tag/v2.3.6) · [Provider cooldown change](https://github.com/mornyeapp/Mornye-Python/pull/322)

### Rehearse a registry install

Manual **Release build check** runs push the selected images to a disposable registry bound to the runner’s loopback interface. The workflow checks the Git commit embedded in the Compose ZIP and in each image label. It hashes the manifests served by the registry and checks that each platform manifest refers to the tested image configuration. It removes the local registry tags, then pulls by manifest digest through the Compose files from the extracted ZIP. It checks the pulled image IDs and commit labels, and verifies that the pulled starter exports an M3U8.

Keep `release-registry-digests.json` alongside the image inventories. It records the revision, platform, image ID, tag digest, and platform manifest digest for each tested image in the disposable registry.

When preparing a release, also select **Save the tested library-only images as an OCI layout artifact** on each architecture run. Download **release-image-layout** from both runs and keep the two `release-image-layout.tar` files in separate architecture directories. Each layout contains the tested `runtime` and `dashboard` images. The workflow copies them by platform manifest digest and checks the archived manifests against the rehearsal before uploading them. ORAS can copy a retained image to a registry from the tar archive. [ORAS copy](https://oras.land/docs/commands/oras_cp/)

Run [Assemble release images](../.github/workflows/release-image-assembly.yml) with the two **Release build check** run IDs from the same repository and commit. The workflow downloads the retained images, checks the reports against their originating runs, and uploads **verified-release-image-layout** with the combined OCI archive, both reports, and a checksum file. Use a private rehearsal repository while the binaries are under review, since artifacts in a public repository are accessible to signed-in GitHub users.

To assemble the same archive locally, use Python 3.11 or later and ORAS 1.4. Supply the retained archives and their digest reports from the same commit.

```bash
python3 scripts/assemble-release-image-layout.py \
  --amd64 amd64/release-image-layout.tar amd64/release-registry-digests.json \
  --arm64 arm64/release-image-layout.tar arm64/release-registry-digests.json \
  beetlist-release-images.tar
```

The command assembles the `runtime` and `dashboard` multi-platform indexes locally. It checks each platform manifest against its rehearsal record and verifies the configuration, revision label, and layer checksums before writing the archive.

### Stage the audited images

When you are ready to stage GHCR images, enable **Upload the verified candidate images to this repository's GHCR packages** on the assembly run. The companion job uses the repository's workflow token to write candidate tags to the `-runtime` and `-dashboard` packages under its GHCR name. For existing packages, give the repository **Write** under **Manage Actions access** on both package pages. Candidate tags on public packages are publicly accessible as soon as the job uploads them. [GitHub Actions package access](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility#github-actions-access-for-packages-scoped-to-personal-accounts)

For local staging, sign in with `oras login` if the destination requires authentication. Supply the registry and shared image name prefix. The command appends `-runtime` or `-dashboard` and uses `candidate-` followed by the first 12 characters of the audited Git revision as the tag. Run it as shown to verify the archive and check the destination. Add `--push` when you are ready to upload both images. [ORAS login](https://oras.land/docs/commands/oras_login/)

```bash
python3 scripts/stage-release-images.py \
  --repository-prefix ghcr.io/example/beetlist \
  beetlist-release-images.tar \
  amd64/release-registry-digests.json arm64/release-registry-digests.json
```

If the upload stops partway through, rerun the same command with `--push`. The staging command skips a tag that already points to the audited image and stops if a tag points to a different digest.

### Promote a release version

When the staged images and their source bundle are ready, run [Promote release image tags](../.github/workflows/release-image-promotion.yml) with the two **Release build check** run IDs and the intended version. By default it uploads a preview and the rehearsal reports. Enable **Apply the versioned tags after preview succeeds** to recheck the preview in a separate job, apply the tags, and upload the verified release references. Use the same package **Write** access as the staging workflow.

To promote locally, use the same rehearsal reports used for staging. The command verifies both candidate manifests and configurations before checking the two destination tags. Add `--push` to apply the versioned tags to the verified image indexes. The command prints the immutable references for the release notes.

```bash
python3 scripts/promote-release-images.py \
  --repository-prefix ghcr.io/example/beetlist --version v1.2.3 \
  amd64/release-registry-digests.json arm64/release-registry-digests.json
```

If the run stops after publishing one tag, rerun with the same arguments. The command skips matching tags and stops on a conflicting digest. For older rehearsals that used a shorter candidate tag, supply it with `--candidate-tag`.

### Verify the release registry

After the release tags are available, use Docker Buildx and the AMD64 and ARM64 rehearsal reports for that commit. If the registry requires authentication, sign in with `docker login` first. Use the actual runtime and dashboard release tags in place of these examples. [Docker Buildx imagetools inspect](https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/)

```bash
python3 scripts/verify-release-registry.py \
  --runtime ghcr.io/example/beetlist-runtime:VERSION \
  --dashboard ghcr.io/example/beetlist-dashboard:VERSION \
  amd64/release-registry-digests.json arm64/release-registry-digests.json \
  > release-registry-verification.json
```

For public GHCR packages, add `--public-ghcr` to verify anonymous access without Docker or registry credentials. This mode uses only `ghcr.io`. The check verifies that both tags serve the exact rehearsed platform manifests and image configurations. It prints each tag’s immutable multi-platform reference. Keep the report with the release inventory and source bundle. If the registry reports different platform digests, verify the release images and refresh the source and notice records before publishing the links.

The registry check also imports a synthetic track with beets 2.9.0 in a separate disposable library. It backs up that database, then runs the pulled starter without re-importing the track. The check verifies the migration to relative paths, the preserved item ID, and the exported playlist. It checks that the original audio and backup database stay byte-identical. [beets portable path migration](https://beets.readthedocs.io/en/v2.14.1/changelog.html)

The check starts the pulled runtime and dashboard as the default library-only stack using the fresh starter's fixture state and disables networking for the monitor. It verifies that the monitor publishes its audio inventory, then starts the dashboard behind a disposable NGINX reverse proxy. The client verifies the temporary TLS certificate, sign-in, secure session cookies, the favicon, and playlist counts. The check confirms that the proxy overwrites the forwarded scheme and that signed-out requests cannot read playlist status. [NGINX proxy headers](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header)

On a Docker host, first run `bash scripts/check-release-images.sh` to build the rehearsal images. Then run `bash scripts/check-registry-install.sh` from the same checkout. It creates a Git source ZIP from that commit. To test a GitHub source ZIP for the same commit, pass its path as the first argument. Set `BEETLIST_DOWNLOADER_TARGET=none` for both commands to run the library-only release check. Use a fresh inventory directory for each run. The registry check needs `curl`, `openssl`, `unzip`, and Python 3.

Once candidate images are available from the release registry, verify its access permissions and the same pull workflow. Rehearse with the intended HTTPS reverse proxy. Check the downloader through its private socket on the selected network. Use these results to establish the supported platform list.

### Rehearse an existing library locally

On the Docker host, use a checkout of the candidate revision and its prepared runtime image. Choose a saved playlist state JSON and its corresponding M3U8 export from the same reconciliation. Use an account that can read the original database, media, snapshot, and export and can run Docker. The indexed audio paths should resolve under the starter's container media mount.

```bash
bash scripts/check-existing-library.sh \
  beetlist-runtime:rehearsal \
  /path/to/beets/library.db \
  /path/to/media \
  /path/to/state/playlists/PLAYLIST_ID.json \
  /path/to/playlists/Playlist.m3u8
```

The script makes a consistent SQLite backup in a private temporary directory and runs the starter with a copy of the saved playlist state, read-only media, and networking disabled. It checks database integrity, preserved item IDs, that the exported paths resolve to files, and that the playlist entries and their order match the baseline. The printed directory contains the database copy and exports for review. Remove it when you finish reviewing the result. The registry rehearsal runs the same script against its synthetic legacy library.

### Rehearse the GitHub source archive

A manual **Release build check** downloads GitHub’s source ZIP for the exact commit used to build the images. The registry rehearsal confirms the ZIP and both images identify that commit, then uses the extracted Compose files for the starter, existing-library migration, and dashboard install. Users get those files from GitHub’s automatic release archives. [GitHub release archives](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)

## Prepare the public commit history

Clean up the commit history after the release candidate is stable and before publishing the first public Git refs. Keep the development branch and deployed revisions in the private repository so existing image pins and rollback instructions still point to the source they were built from.

1. Audit the history now and repeat the audit on the public refs before release. Check the commits and tags that will be reachable, including deleted files, commit messages, author metadata, and historical configuration. A clean working tree only describes the current snapshot. Rotate any credentials found in history. [GitHub guidance on sensitive history](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)
2. Record the reviewed release candidate and create a separate worktree for public history preparation. Where the proposed base history is suitable for publication, use interactive rebase to combine same-feature follow-ups and reword unclear messages. Keep independent migrations, behavior changes, and packaging changes separate when that helps a reviewer trace a regression. If the private ancestry cannot be published, use a sanitized snapshot as the public starting point and preserve applicable contributor attribution and upstream notices. [Git history rewriting](https://git-scm.com/book/en/v2/Git-Tools-Rewriting-History)
3. Use `git diff --exit-code <reviewed-candidate> <public-candidate> --` to verify that a history-only cleanup yields the same tree. If release preparation also changes files, review that diff separately. Re-run the tests and image rehearsals from the exact public candidate and build release images from its commit ID.
4. Publish only verified public refs. If making an existing private repository public, review all refs and published artifacts first.

## Prepare a public release

1. Select the BeetList repository license. Record the dependency licenses and notices, including the contents inherited from each base image. Check that the release context and artifacts exclude secrets, personal settings, and deployment-specific data.
2. Prepare and verify the public commit history. Record the final source commit, dependency versions, provider bundle digests, and platform smoke results.
3. Publish versioned images from the verified commit. Keep the downloader optional. Link the image packages to their source repository in the registry metadata. [GitHub Container Registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#labelling-container-images)
4. Attach the source and notices bundle for the published images and its SHA-256 checksum. List the versioned image references near the top of the release notes. Direct users to GitHub’s source archives for the Compose files, link the deployment instructions, and document persistent mounts, upgrades, and rollback.

### Package source and notices

Collect the audited dependency sources and supplemental notices in a prepared directory. Put the source manifest and the exact `git archive` tarball under `sources/`. Name the tarball `beetlist-<first-12-commit-characters>.tar.gz` and generate it from the commit rather than a worktree. Put the two image inventories for each architecture under `inventories/amd64/` and `inventories/arm64/`, and put the corresponding `runtime-notices.tar.gz` and `dashboard-notices.tar.gz` files under `notices/images/<architecture>/`.

After verifying the promoted tags, run the packager with the final registry report. It checks the source revision, image configurations, and platform records before writing the ZIP and `SHA256SUMS` to a new directory. Attach both files to the release. GitHub provides the Compose files through its automatic source archives.

```bash
python3 scripts/bundle-release-sources.py --version v1.2.3 \
  /path/to/prepared-sources release-registry-verification.json /path/to/new-release-assets
```

### Verify the public GitHub release

After publishing the GitHub release, use the local `SHA256SUMS` from the prepared assets and the full rehearsed commit. The verifier checks the public Git tag, compares GitHub’s reported SHA-256 digests with the local checksum list, and downloads the small public `SHA256SUMS` file for a byte-for-byte comparison. GitHub’s automatic source archives are tied to the verified tag. The check uses anonymous access and leaves the release unchanged. [GitHub release asset API](https://docs.github.com/en/rest/releases/assets)

```bash
python3 scripts/verify-github-release.py \
  --repo OWNER/REPO --tag v1.2.3 --revision FULL_REHEARSED_COMMIT \
  --checksums /path/to/SHA256SUMS
```
