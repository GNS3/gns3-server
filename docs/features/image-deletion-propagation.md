# Image deletion propagation across computes

## Overview

In a multi-compute deployment the **controller + local image list is the single authority** for images. Additions already self-heal: a node start pushes its image to the compute it runs on, so drift in the "added" direction heals lazily. The only change that never healed by itself was a deletion — a compute kept an image the authority had removed forever. This feature closes that gap: every image deletion on the controller + local is propagated to the remote computes, and each compute reconciles its images against the authority every time it connects, so computes that were offline at deletion time catch up too.

Docker images follow the same authority as a *named action*: deleting a Docker image on one compute deletes the same image on the other computes, each target applying its own guards. There is no bulk sweep anywhere — only images that are named by a controller-side deletion move.

## Terms

| Term | Meaning |
|---|---|
| Authority | The controller + local image list; what it holds exists, what it dropped must disappear everywhere |
| Whitelist | The controller-side scan of its images directories (the filesystem, not the database — a manually removed file counts as deleted) |
| Stray | An image a compute holds but the authority no longer does |
| Propagation | The controller fanning one named deletion out to every remote compute |
| Reconciliation | The per-connect cleanup that deletes strays from a compute (and delivers deferred Docker deletions) |
| Deferred deletion | A Docker deletion queued while its target compute was unreachable, delivered at the next connection |
| Canonical image name | A normalized Docker reference used as cross-compute identity: an explicit registry stays part of the name, `docker.io`, `library/` and `:latest` defaults are made explicit |

The diagrams below use a controller with its local compute and two remote computes (compute A holds a copy of the deleted image, compute B does not); the walkthrough follows `foo.qcow2`, a QEMU image the authority deleted.

## Architecture

```mermaid
flowchart LR
    subgraph C["controller + local"]
        CAT["image list (authority)"]
        WL["whitelist scan"]
        GUARD["reference guard"]
    end
    subgraph RA["compute A"]
        IA["disk image copies"]
        DA["docker daemon"]
    end
    subgraph RB["compute B"]
        IB["disk image copies"]
        DB["docker daemon"]
    end
    CAT <-->|"HTTP API: push on node start, delete on authority change"| IA
    CAT <-->|"HTTP API"| IB
    WL -.->|"reads the same files as the authority"| CAT
    GUARD -.->|"project node properties + template image fields"| CAT
    DA ---|"named deletions, per-compute guards"| DB
```

The authority owns the decisions; the computes only ever execute a named DELETE for a disk image (addressed by the path relative to the emulator images directory — the same destination the push uses) or a Docker image (addressed by its canonical name). Docker images are per-compute artifacts managed through each daemon, so they never join the disk-image reconciliation; they only follow named deletions.

## Deleting an image from the controller + local

The guards run before anything is touched: an image referenced by a template, or by a node in any project (opened or closed), is refused with a conflict naming the referents — `force=true` overrides the Docker project guard, the disk-image route requires the references to go first.

```mermaid
sequenceDiagram
    participant U as Client
    participant C as Controller
    participant A as Compute A - holds foo.qcow2
    participant B as Compute B - never had it

    U->>C: DELETE /v3/images/qemu/foo.qcow2
    C->>C: refuse if a template or project references it
    C->>C: remove file, .md5sum sidecar, catalog row
    par propagation - one line per target in the log
        C->>A: DELETE /qemu/images/foo.qcow2
        A-->>C: 204 deleted (INFO)
    and
        C->>B: DELETE /qemu/images/foo.qcow2
        B-->>C: 404 missing (debug, tolerated)
    end
    C-->>U: 204
    C->>C: emit image.deleted with the per-target outcomes
    Note over C,B: a target that was unreachable (or timed out) gets nothing here — reconciliation hands it its DELETE at the next connect
```

The same fan-out runs behind every deletion path: the single-image DELETE, a template deletion with `prune_images=true`, and the repository prune (one audit line per image, then propagation per image). A template delete with pruning locks each image, removes file and sidecar, drops the catalog row, then propagates — identical semantics to the image manager.

## Connect-time reconciliation

Every time a remote compute connects, the controller walks its disk images against the whitelist. Reconciliation waits until the controller finished loading its projects, so the reference guard never snapshots a half-loaded project list.

```mermaid
flowchart LR
    subgraph T["trigger"]
        CON["compute connects"]
    end
    subgraph S["snapshot"]
        SW["whitelist = controller filesystem scan"]
        SR["referenced basenames = project nodes + templates"]
    end
    subgraph V["valve"]
        VR{"controller images directory exists?"}
    end
    subgraph D["per remote image"]
        Q1{"in whitelist?"}
        Q2{"name referenced?"}
    end
    CON --> VR
    VR -->|"no"| SKIP["skip the whole run (unmounted images volume)"]
    VR -->|"yes"| SW
    SW --> Q1
    SR -.-> Q2
    Q1 -->|"yes"| KEEP["keep"]
    Q1 -->|"no"| Q2
    Q2 -->|"yes"| REPORT["skip, report (may be the last surviving copy)"]
    Q2 -->|"no"| DEL["DELETE stray"]
    DEL --> DEF["deliver deferred Docker deletions"]
```

A controller holding no image of a type at all is a legal authority state (it deleted its last one): the reconciliation proceeds and shouts about the mass deletion in the log. The unmounted-images-volume valve above is the only hard skip, because a missing root would empty every whitelist at once. After the disk images, the Docker deletions queued while this compute was offline are delivered.

## Docker image deletions

`DELETE /v3/computes/{compute_id}/docker/images/{name}` is a named action: by default the same image is deleted on the other computes too (`propagate=false` restricts it to the addressed compute). Each target resolves independently:

| Target state | Outcome |
|---|---|
| A project on the target references the image, `force=false` | `skipped` (with `referenced_by_projects`) — the guard is controller-side knowledge and runs for offline targets too |
| The daemon holds the image | `deleted` |
| The daemon does not hold it | `missing` — a tolerated 404 (the compute answers 404, not the generic NodeError 409, so "absent" never masquerades as a conflict) |
| The daemon refuses (a container uses it) | `failed` with the daemon's conflict |
| Target unreachable or timed out | `queued` — delivered at its next connection; a delivery answering 404 is dropped |

The cross-compute identity is the canonical image name: `quay.io/foo/bar:1` and the Docker Hub image `foo/bar:1` are different images, while `alpine`, `library/alpine:latest` and `docker.io/library/alpine` are the same one. A queued deletion is delivered without re-running the guards: the guard ran at queue time, and a Docker image is a re-pullable artifact the next node start would sync back anyway.

## API endpoints

| Method | Path | Description | Privilege |
|---|---|---|---|
| DELETE | `/v3/images/{image_path}` | Delete an image and propagate | Image.Allocate |
| POST | `/v3/images/prune/preview` | List prunable candidates, mint the one-time token | Image.Allocate |
| DELETE | `/v3/images/prune` | Delete the confirmed images, propagate each | Image.Allocate |
| DELETE | `/v3/computes/{id}/docker/images/{name}` | Delete a Docker image, propagate by default (`propagate`, `force`) | Compute.Modify |
| DELETE | `/v3/compute/{qemu\|iou\|dynamips}/images/{path}` | Compute-side primitive: delete the image and its sidecar | compute auth |

## Notifications

| Event | When | Payload |
|---|---|---|
| `image.deleted` | a disk-image deletion propagated | `image`, `image_type`, `computes[]` (per-target status) |
| `docker.image.deleted` | a Docker deletion completed or was delivered | `compute_id`, `image`, `referenced_by_templates`, `referenced_by_projects`, `computes[]`, `deferred` on a deferred delivery |
| `docker.image.delete.queued` | a Docker deletion was queued for an offline compute | `compute_id`, `image` |
| `compute.images.reconciled` | a connect-time reconciliation deleted, skipped or failed | `compute_id`, `deleted[]`, `skipped[]`, `failed[]`, `types_failed[]` |

## Notes

- **Trust model**: a propagation is a controller-level action applying the fleet-wide image list. It is not re-checked against the caller's privileges on each target compute — the entry-point privilege is the check.
- **Manual deletions self-heal in both directions**: an image manually removed on a compute is pushed back by the next node start that needs it (if the authority still holds it); an image manually added to a compute is removed by the next reconciliation (if the authority does not).
- Images stored outside the controller's images directories are deleted locally but their propagation is skipped: a compute can only be addressed by basename there, which could hit a different, live image under the same name.
- The deferred Docker deletion queue lives in memory: a controller restart drops entries that were acknowledged as queued.
