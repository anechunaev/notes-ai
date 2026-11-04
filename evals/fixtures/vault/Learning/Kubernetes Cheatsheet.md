# Kubernetes Cheatsheet

## Basics
- `kubectl get pods -A`
- `kubectl apply -f deploy.yaml`

## Debugging
- `kubectl describe pod <name>` shows events (image pull errors, OOMKilled).
- `kubectl logs <pod> --previous` for the crashed container.
- `kubectl exec -it <pod> -- sh` to get a shell.
- `kubectl get events --sort-by=.lastTimestamp`
