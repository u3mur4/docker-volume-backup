# Docker Volume Backup

A Python script for backing up Docker named volumes with support for Docker Compose services, notifications, and backup intervals.

## Features

- **Volume Backup**: Backs up Docker named volumes using rsync
- **Service Management**: Automatically stops running Docker Compose services before backup and restarts them after
- **Backup Intervals**: Skip backups if recent (e.g., `1w`, `3d`, `24h`)
- **Notifications**: Send backup status via Gotify
- **Monitoring**: Push status to Uptime Kuma
- **Permissions**: Set ownership and read permissions for a target user

## Requirements

- Python 3
- `requests` library: `pip install requests`
- `pyyaml` library: `pip install pyyaml`
- `docker` command
- `rsync` command
- `sudo` (if running as non-root or need to set permissions)

## Usage

```bash
python3 docker-volume-backup.py -c backup_config.yaml
```

### Command-line Options

- `-c, --config`: Path to YAML configuration file (default: `backup_config.yaml`)

## Configuration

Edit `backup_config.yaml` to configure your backups.

### Global Settings

| Option | Description |
|--------|-------------|
| `backup_base_dir` | Base directory for storing backups (absolute path) |
| `target_user` | User to set read permissions for after backup (optional) |
| `gotify` | Gotify notification settings (see below) |
| `uptime_kuma` | Uptime Kuma push settings (see below) |

### Service Configuration

Each service to back up must have:

| Option | Description |
|--------|-------------|
| `compose_dir` | Absolute path to the docker-compose directory |
| `service_name` | Name of the service in the compose file |
| `volumes` | List of named volumes to back up |
| `skip` | Optional list of rsync exclude patterns to skip within each volume (for example, `files_trashbin`) |
| `backup_interval` | Optional interval to skip backups (e.g., `1w`, `3d`, `24h`, `30m`) |

### Gotify Notifications (Optional)

```yaml
gotify:
  enabled: true
  url: "https://gotify.example.com"
  token: "YOUR_TOKEN"
  notify_on:
    - start
    - finish_success
    - finish_fail
  priority:
    start: 4
    finish_success: 5
    finish_fail: 8
```

### Uptime Kuma Push (Optional)

```yaml
uptime_kuma:
  enabled: true
  push_url: "https://uptimekuma.example.com/api/push/YOUR_KEY"
```

## Example Configuration

```yaml
backup_base_dir: "/mnt/data/backup/docker-volumes"
target_user: "fumito"

services:
  - compose_dir: /mnt/data/docker-compose/traefik
    service_name: traefik
    volumes:
      - traefik_letsencrypt
    backup_interval: 1w

  - compose_dir: /mnt/data/docker-compose/nextcloud
    service_name: nextcloud
    volumes:
      - nextcloud_data
    skip:
      - "files_trashbin"
      - "*/files_trashbin"
```

## Backup Process

1. Load configuration from YAML file
2. Send start notification (if configured)
3. For each service:
   - Check if backup is needed based on interval
   - Stop the service if running
   - Back up each volume using rsync
   - Restart the service if it was stopped
   - Update backup timestamp
4. Set final permissions
5. Send completion notification (if configured)
6. Push status to Uptime Kuma (if configured)

## Running as Non-root

The script requires:
- Access to Docker socket or membership in the `docker` group
- Read access to volume mountpoints (may need sudo)
- Passwordless sudo for `chown`/`chmod` if setting permissions

## Exit Codes

- `0`: Success
- `1`: Backup completed with errors
- `2`: Critical error (missing dependencies)
