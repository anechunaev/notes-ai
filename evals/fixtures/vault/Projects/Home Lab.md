# Home Lab

## Hardware
- Mini PC: Intel N100, 32 GB RAM, 1 TB NVMe, runs Proxmox VE 8.
- Old ThinkPad as a backup node.
- Synology NAS for backups (RAID 1, 2× 4 TB).

## Services
Proxmox hosts: Home Assistant VM, a Debian LXC with Docker (Jellyfin, Paperless,
Vaultwarden), and a Pi-hole container for DNS ad blocking.

## Backups
Proxmox Backup Server runs nightly at 03:00 to the NAS; keep 7 daily, 4 weekly.
