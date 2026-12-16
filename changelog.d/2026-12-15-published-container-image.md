---
date: 2026-12-15
type: added
impact: medium
title: Published container image for each release
---
Each release now publishes a ready-to-run container image, so a laboratory can install a specific release without building it.

## Technical notes

The `Publish image` workflow builds the `Dockerfile` for `linux/amd64` on a `v*` tag or a manual run and pushes it to `ghcr.io/openbga/environmental-lims` as `:sha-<commit>` (and `:<tag>` for a tag), with `org.opencontainers.image.source` and `org.opencontainers.image.revision` labels. It first migrates a disposable database, creates a lab with `setup_lab` and checks `/ready/`. The job summary gives the `@sha256:` digest and the source commit; pin deployments to the digest. See "Published container image" in `docs/operations.md`.
