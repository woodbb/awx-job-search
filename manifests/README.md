# Kubernetes deployment (Kustomize)

This directory contains a Kustomize `base` plus two overlays:

- **`overlays/development`** — namespace `development`, 1 replica, image tag
  `develop`, resources prefixed with `dev-`, ingress host
  `dev-awx-job-search.example.com`.
- **`overlays/main`** — namespace `main`, 2 replicas, image tag `main`,
  ingress host `awx-job-search.example.com` (as requested).

## Structure

```
manifests/
├── base/
│   ├── deployment.yaml     # Deployment (envFrom ConfigMap + Secret, session PVC mount, /healthz probes)
│   ├── service.yaml        # ClusterIP service, port 80 -> 8080
│   ├── ingress.yaml        # Ingress (nginx class, TLS, host awx-job-search.example.com)
│   ├── configmap.yaml      # Non-secret AWX_* + SESSION_* settings
│   ├── secret.yaml         # Placeholder for SECRET_KEY — replace before use
│   ├── session-pv.yaml     # PersistentVolume backing filesystem sessions (example hostPath; replace for real clusters)
│   ├── session-pvc.yaml    # PersistentVolumeClaim mounted at /data/sessions, ReadWriteMany
│   └── kustomization.yaml
└── overlays/
    ├── development/
    │   ├── kustomization.yaml
    │   ├── ingress-patch.yaml   # dev hostname override
    │   └── session-patch.yaml  # dev-specific storageClassName/hostPath (avoids colliding with main's PV)
    └── main/
        └── kustomization.yaml
```

## Authentication model

There is **no AWX credential stored in this cluster's ConfigMap/Secret**.
Every user logs in at `/login` with their own AWX username/password; the app
authenticates that request straight through to AWX and keeps the (encrypted)
credential only in that user's own server-side session. `SECRET_KEY` in
`base/secret.yaml` is only used to derive the session-encryption key and to
sign the Flask session cookie — it never grants AWX access on its own.

## Session storage (PersistentVolume)

Sessions are stored on disk via Flask-Session (filesystem backend) at
`SESSION_FILE_DIR` (`/data/sessions` by default), backed by the
`awx-job-search-sessions` PVC mounted into the Deployment. This directory
must be shared across all replicas of the same environment — if a user's
session lands on pod A but their next request is routed to pod B, that pod
needs to read the same session file.

- `base/session-pv.yaml` ships with a **hostPath example** (fine for a
  single-node kind/minikube/k3s cluster). For any real multi-node cluster,
  replace it with a `ReadWriteMany`-capable volume: NFS, AWS EFS
  (`efs-csi-driver`), Azure Files, or GCP Filestore.
- Because `PersistentVolume` objects are cluster-scoped (not namespaced),
  `overlays/development/session-patch.yaml` gives the dev PV/PVC their own
  `storageClassName` (`awx-job-search-sessions-dev`) and hostPath, so the
  `development` and `main` environments never bind to each other's volume
  when deployed to the same cluster.
- `overlays/main` runs 2 replicas against the shared PVC — that's why the
  volume must support `ReadWriteMany`. If your cluster can't provide RWX
  storage, either drop `main` to 1 replica or add an nginx ingress
  session-affinity annotation (`nginx.ingress.kubernetes.io/affinity: cookie`)
  to pin each user to one pod instead (accepting that a pod restart drops
  their session and forces re-login).

## Before deploying

1. **Do not commit real secrets.** Replace the value in `base/secret.yaml`
   (or override via a secret manager / `kubectl create secret` / CI secret
   injection) with a random `SECRET_KEY` per environment. Keep it stable
   across restarts/replicas — rotating it logs every user out.
2. Update `AWX_HOST` in `base/configmap.yaml` (or patch it per-overlay) to
   point at your AWX instance.
3. Replace `base/session-pv.yaml`'s `hostPath` with your cluster's real
   `ReadWriteMany` storage (see above) before deploying to production.
4. Update the `images.newTag` in each overlay's `kustomization.yaml` to
   match the image tag your CI pipeline actually pushes, and point
   `deployment.yaml`'s `image:` at your real registry
   (e.g. `ghcr.io/your-org/awx-job-search`).
5. Confirm `ingressClassName: nginx` in `base/ingress.yaml` matches your
   cluster's ingress controller (adjust if using a different controller).

## Preview / apply

```bash
# Render manifests without applying
kubectl kustomize manifests/overlays/development
kubectl kustomize manifests/overlays/main

# Apply
kubectl apply -k manifests/overlays/development
kubectl apply -k manifests/overlays/main
```

Both overlays were validated locally with `kubectl kustomize` to confirm
name references (Service/ConfigMap/Secret/PVC) are rewired correctly, the
`main` overlay's Ingress resolves to `awx-job-search.example.com`, and the
dev/main `PersistentVolume`s use distinct `storageClassName`/`hostPath`
values so they don't collide when both are applied to the same cluster.
