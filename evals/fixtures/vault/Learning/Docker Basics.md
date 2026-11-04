# Docker Basics

- `docker build -t name .` builds an image from the Dockerfile
- `docker run --rm -it name` runs a throwaway container
- Layers are cached: put rarely-changing steps (dependency install) first
- Multi-stage builds keep the final image small
