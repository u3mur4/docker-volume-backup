#!/usr/bin/env python3

import os
import sys
import subprocess
import logging
import time
import shutil
import pwd
import grp
import argparse
from datetime import datetime
from typing import List, Dict, Optional, Any, Set
import urllib.parse

# --- Attempt to import required libraries ---
try:
    import requests
except ImportError:
    print("Error: The 'requests' library is required. Please install it using 'pip install requests'")
    sys.exit(1)

try:
    import yaml
except ImportError:
    print("Error: The 'PyYAML' library is required. Please install it using 'pip install pyyaml'")
    sys.exit(1)

# --- Constants ---
DOCKER_CMD = shutil.which("docker") or "docker" # Find docker executable
RSYNC_CMD = shutil.which("rsync") or "rsync"
SUDO_CMD = shutil.which("sudo") or "sudo"
REQUESTS_TIMEOUT = (10, 30) # connect_timeout, read_timeout
UPTIME_KUMA_TIMEOUT = 10 # Timeout specifically for Uptime Kuma ping
DEFAULT_CONFIG_FILE = "backup_config.yaml"

# --- Logging Setup ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# --- Data Structure for Services ---
class ServiceInfo:
    def __init__(self, compose_dir: str, service_name: str, volumes: List[str]):
        if not service_name:
             raise ValueError("service_name cannot be empty.")
        if not compose_dir or not os.path.isabs(compose_dir):
             raise ValueError(f"compose_dir '{compose_dir}' must be an absolute path.")
        self.compose_dir = compose_dir
        self.compose_file = os.path.join(compose_dir, "docker-compose.yml")
        self.service_name = service_name # Used for backup folder name & service operations
        self.volumes = [v.strip() for v in volumes if v and v.strip()] # Clean up volume names

    def __repr__(self):
        return (f"ServiceInfo(service='{self.service_name}', "
                f"compose_file='{self.compose_file}', volumes={self.volumes})")

# --- Configuration Loading Function ---
def load_configuration(config_path: str) -> Optional[Dict[str, Any]]:
    """Loads configuration from YAML file."""
    logging.info(f"Loading configuration from: {config_path}")
    config: Dict[str, Any] = {
        'backup_base_dir': None,
        'target_user': None,
        'gotify': None,
        'uptime_kuma': None,
        'services': []
    }

    try:
        with open(config_path, 'r') as f:
            config_data = yaml.safe_load(f)
    except FileNotFoundError:
        logging.critical(f"CRITICAL ERROR: Configuration file not found at '{config_path}'.")
        return None
    except yaml.YAMLError as e:
        logging.critical(f"CRITICAL ERROR: Failed to parse YAML configuration file '{config_path}': {e}")
        return None
    except Exception as e:
        logging.critical(f"CRITICAL ERROR: An unexpected error occurred reading configuration file '{config_path}': {e}")
        return None

    if not config_data:
        logging.error(f"Configuration file '{config_path}' is empty.")
        return config # Return default empty config

    # --- Load Global Settings ---
    config['backup_base_dir'] = config_data.get('backup_base_dir')
    config['target_user'] = config_data.get('target_user') # Optional, can be None or empty

    if not config['backup_base_dir']:
        logging.critical(f"CRITICAL ERROR: 'backup_base_dir' is missing or empty in '{config_path}'.")
        return None
    if not os.path.isabs(config['backup_base_dir']):
         logging.critical(f"CRITICAL ERROR: 'backup_base_dir' ('{config['backup_base_dir']}') must be an absolute path in '{config_path}'.")
         return None

    logging.info(f" -> Backup Base Directory: {config['backup_base_dir']}")
    if config['target_user']:
        logging.info(f" -> Target User for Permissions: {config['target_user']}")
    else:
        logging.info(" -> Target User for Permissions: Not specified (will skip final permission setting).")

    # --- Load Gotify Settings (Optional) ---
    gotify_config = config_data.get('gotify')
    if isinstance(gotify_config, dict) and gotify_config.get('enabled', False):
        url = gotify_config.get('url')
        token = gotify_config.get('token')
        notify_on = gotify_config.get('notify_on', [])
        priorities = gotify_config.get('priority', {})

        if url and token:
            config['gotify'] = {
                'url': url.rstrip('/'), # Remove trailing slash if present
                'token': token,
                'notify_on': set(notify_on) if isinstance(notify_on, list) else set(),
                'priority': {
                    'start': priorities.get('start', 4),
                    'finish_success': priorities.get('finish_success', 5),
                    'finish_fail': priorities.get('finish_fail', 8),
                }
            }
            logging.info(f" -> Gotify Notifications: Enabled (URL: {config['gotify']['url']}, Notify on: {', '.join(config['gotify']['notify_on']) or 'None'})")
        else:
            logging.warning(" -> Gotify configuration found but 'url' or 'token' is missing or empty. Notifications disabled.")
            config['gotify'] = None # Disable if incomplete
    else:
        logging.info(" -> Gotify Notifications: Disabled or not configured.")
        config['gotify'] = None

    # --- Load Uptime Kuma Settings (Optional)
    kuma_config = config_data.get('uptime_kuma')
    if isinstance(kuma_config, dict) and kuma_config.get('enabled', False):
        push_url = kuma_config.get('push_url')
        if push_url and push_url.strip().startswith(('http', 'https')):
            config['uptime_kuma'] = {
                'push_url': push_url.strip()
            }
            logging.info(f" -> Uptime Kuma Push: Enabled (URL: {config['uptime_kuma']['push_url']})")
        else:
            logging.warning(" -> Uptime Kuma configuration found but 'push_url' is missing, empty, or invalid. Push disabled.")
            config['uptime_kuma'] = None # Disable if incomplete
    else:
        logging.info(" -> Uptime Kuma Push: Disabled or not configured.")
        config['uptime_kuma'] = None
    # --- End Uptime Kuma Section ---

    # --- Load Service Definitions ---
    if 'services' not in config_data or not isinstance(config_data['services'], list):
        logging.warning(f"No 'services' list found or it's not a list in '{config_path}'. No services will be backed up.")
        return config # Return config with empty services list

    services_to_backup = []
    for i, service_config in enumerate(config_data['services']):
        if not isinstance(service_config, dict):
            logging.error(f"Service entry #{i+1} in '{config_path}' is not a dictionary. Skipping.")
            continue
        try:
            required_keys = ['compose_dir', 'service_name', 'volumes']
            if not all(key in service_config for key in required_keys):
                 missing = [key for key in required_keys if key not in service_config]
                 logging.error(f"Service entry #{i+1} in '{config_path}' is missing required key(s): {', '.join(missing)}. Skipping.")
                 continue

            if not isinstance(service_config['volumes'], list):
                 logging.error(f"Service entry #{i+1} ('{service_config.get('service_name', 'N/A')}') in '{config_path}' has a 'volumes' key that is not a list. Skipping.")
                 continue

            service_info = ServiceInfo(
                compose_dir=service_config['compose_dir'],
                service_name=service_config['service_name'],
                volumes=service_config['volumes']
            )
            services_to_backup.append(service_info)
            logging.debug(f"Loaded service config: {service_info}")

        except ValueError as e:
            logging.error(f"Error processing service entry #{i+1} from '{config_path}': {e}. Skipping.")
        except Exception as e:
            logging.error(f"Unexpected error processing service entry #{i+1} from '{config_path}': {e}. Skipping.")

    config['services'] = services_to_backup
    logging.info(f"Successfully loaded {len(services_to_backup)} service configurations.")
    return config

# --- Helper Functions ---

def run_command(command: List[str], check: bool = True, capture_output: bool = False, timeout: int = 120) -> Optional[subprocess.CompletedProcess]:
    """Runs an external command using subprocess."""
    command_str = ' '.join(command)
    logging.debug(f"Running command: {command_str}")
    try:
        result = subprocess.run(
            command,
            check=check, # Raise CalledProcessError if return code is non-zero
            capture_output=capture_output,
            text=True,
            timeout=timeout
        )
        logging.debug(f"Command completed successfully: {command_str}")
        if capture_output:
            logging.debug(f" -> stdout: {result.stdout.strip()}")
            logging.debug(f" -> stderr: {result.stderr.strip()}")
        return result
    except subprocess.CalledProcessError as e:
        if check:
            logging.error(f"Command failed: {command_str} (Return Code: {e.returncode})")
            if e.stdout: logging.error(f" -> stdout: {e.stdout.strip()}")
            if e.stderr: logging.error(f" -> stderr: {e.stderr.strip()}")
            return None
        else:
            logging.debug(f"Command finished with non-zero code (check=False): {command_str} (Return Code: {e.returncode})")
            return e
    except subprocess.TimeoutExpired:
        logging.error(f"Command timed out: {command_str}")
        return None
    except FileNotFoundError:
        logging.error(f"Command not found: {command[0]}. Is it installed and in PATH?")
        return None
    except Exception as e:
        logging.error(f"An unexpected error occurred running command '{command_str}': {e}")
        return None


def set_backup_permissions(base_dir: str, target_user: Optional[str]) -> bool:
    """Sets ownership and read permissions on the backup directory using sudo."""
    if not target_user:
        logging.info("Target user not specified, skipping permission setting.")
        return True # Not an error to skip

    logging.info(f"Setting ownership and read permissions for user '{target_user}' on backup directory: {base_dir}")

    if not os.path.isdir(base_dir):
        logging.error(f"Base backup directory '{base_dir}' does not exist. Cannot set permissions.")
        return False

    try:
        user_info = pwd.getpwnam(target_user)
        target_gid = user_info.pw_gid
        target_group = grp.getgrgid(target_gid).gr_name
    except KeyError:
        logging.error(f"Target user '{target_user}' does not exist. Cannot set permissions.")
        return False
    except Exception as e:
        logging.error(f"Error looking up user '{target_user}': {e}")
        return False

    if not SUDO_CMD:
        logging.error("sudo command not found. Cannot set permissions.")
        return False

    logging.info(f" -> Changing ownership recursively to {target_user}:{target_group} (requires sudo)...")
    chown_cmd = [SUDO_CMD, "chown", "-R", f"{target_user}:{target_group}", base_dir]
    if run_command(chown_cmd) is None:
        logging.error(f"Failed to change ownership of '{base_dir}'. Check sudo permissions or run script as root.")
        return False

    logging.info(" -> Setting permissions recursively (User: rwX, Group/Other: rX)...")
    chmod_cmd = [SUDO_CMD, "chmod", "-R", "u=rwX,go=rX", base_dir]
    if run_command(chmod_cmd) is None:
         logging.error(f"Failed to set permissions on '{base_dir}'. Check sudo permissions.")
         return False

    logging.info(f"Permissions set successfully for '{base_dir}'.")
    return True

def is_service_running(compose_file: str, service_name: str) -> bool:
    """Checks if a specific service defined in a compose file is running."""
    if not os.path.isfile(compose_file):
        logging.error(f"Compose file '{compose_file}' not found. Cannot check status for service '{service_name}'.")
        return False

    cmd = [DOCKER_CMD, "compose", "-f", compose_file, "ps", "--filter", "status=running", "-q", service_name]
    result = run_command(cmd, check=False, capture_output=True)

    if isinstance(result, subprocess.CalledProcessError):
        logging.warning(f"Command failed checking status for service '{service_name}' in '{compose_file}'. Assuming not running. Error: {result.stderr.strip()}")
        return False
    elif result is None:
        logging.error(f"Failed to execute docker compose command for service '{service_name}'. Cannot determine status.")
        return False
    elif result.stdout.strip():
        logging.debug(f"Service '{service_name}' from '{compose_file}' is running.")
        return True
    else:
        logging.debug(f"Service '{service_name}' from '{compose_file}' is not running (or no running containers found).")
        return False


def stop_container(compose_file: str, service_name: str) -> bool:
    """Stops a container service using docker compose."""
    logging.info(f"Stopping service '{service_name}' using compose file '{compose_file}'...")
    cmd = [DOCKER_CMD, "compose", "-f", compose_file, "stop", "--timeout", "60", service_name]
    if run_command(cmd) is None:
        logging.error(f"Failed to stop service '{service_name}' gracefully. Check container logs.")
        return False
    time.sleep(3)
    logging.info(f"Service '{service_name}' stopped.")
    return True

def start_container(compose_file: str, service_name: str) -> bool:
    """Starts a container service using docker compose."""
    logging.info(f"Starting service '{service_name}' using compose file '{compose_file}'...")
    cmd = [DOCKER_CMD, "compose", "-f", compose_file, "up", "-d", service_name]
    if run_command(cmd) is None:
        logging.error(f"Failed to start service '{service_name}'.")
        return False
    logging.info(f"Service '{service_name}' started.")
    return True

def get_volume_host_path(volume_name: str) -> Optional[str]:
    """Gets the host path (Mountpoint) of a Docker named volume."""
    logging.debug(f"Inspecting volume '{volume_name}' for host path...")
    cmd = [DOCKER_CMD, "volume", "inspect", "--format", "{{ .Mountpoint }}", volume_name]
    result = run_command(cmd, check=False, capture_output=True)

    if result is None or result.returncode != 0 or not result.stdout.strip():
        logging.error(f"Could not find host path for volume '{volume_name}'. Does the volume exist?")
        if result and result.stderr: logging.error(f" -> Docker Error: {result.stderr.strip()}")
        return None
    else:
        path = result.stdout.strip()
        logging.debug(f"Found host path for volume '{volume_name}': {path}")
        return path

def backup_volume(volume_name: str, backup_base_dir: str, service_backup_name: str) -> bool:
    """Backs up a single named volume using rsync."""
    if not volume_name:
        logging.warning(f"Empty volume name provided for service '{service_backup_name}'. Skipping volume backup.")
        return True

    volume_host_path = get_volume_host_path(volume_name)
    if not volume_host_path:
        logging.error(f"Failed to get host path for volume '{volume_name}'. Skipping backup for this volume (service: '{service_backup_name}').")
        return False

    if not os.path.isdir(volume_host_path):
        logging.error(f"Source volume path '{volume_host_path}' for volume '{volume_name}' (service: '{service_backup_name}') does not exist or is not accessible. Skipping.")
        if volume_host_path.startswith("/var/lib/docker/volumes") and os.geteuid() != 0:
             logging.warning(" -> This path often requires root privileges. Consider running the script with sudo.")
        return False

    destination_path = os.path.join(backup_base_dir, service_backup_name, volume_name)

    logging.info(f"Backing up volume '{volume_name}' (service: '{service_backup_name}') from '{volume_host_path}'")
    logging.info(f" -> Destination: '{destination_path}'")

    try:
        os.makedirs(destination_path, exist_ok=True)
    except OSError as e:
        logging.error(f"Failed to create backup directory '{destination_path}': {e}")
        return False

    # Add trailing slash to source for rsync to copy contents *into* destination
    source_path_rsync = os.path.join(volume_host_path, '')

    rsync_base_cmd = [
        RSYNC_CMD, "-a", "--delete",
        "--exclude", ".sync",
        "--exclude", "*/.sync",
        source_path_rsync, destination_path
    ]

    run_with_sudo = False
    if os.geteuid() != 0 and not os.access(volume_host_path, os.R_OK | os.X_OK):
         logging.warning(f"Read/execute permissions may be lacking for '{volume_host_path}'. Attempting rsync with sudo.")
         if not SUDO_CMD:
             logging.error("sudo command not found, but needed for rsync. Skipping.")
             return False
         run_with_sudo = True

    rsync_run_cmd = ([SUDO_CMD] + rsync_base_cmd) if run_with_sudo else rsync_base_cmd

    logging.info(" -> Running rsync...")
    if run_command(rsync_run_cmd, timeout=1800) is None:
         logging.error(f"rsync failed for volume '{volume_name}' (service: '{service_backup_name}'). Check rsync output/logs.")
         return False

    logging.info(f"Volume '{volume_name}' backup completed successfully for service '{service_backup_name}'.")
    return True

def send_gotify_notification(config: Dict[str, Any], title: str, message: str, priority: int):
    """Sends a notification via Gotify if configured."""
    if not config or not config.get('gotify'):
        logging.debug("Gotify not configured or disabled, skipping notification.")
        return

    gotify_conf = config['gotify']
    url = gotify_conf['url']
    token = gotify_conf['token']
    api_url = f"{url}/message?token={token}"

    payload = {
        "title": title,
        "message": message,
        "priority": priority
    }

    try:
        logging.debug(f"Sending Gotify notification to {url}...")
        response = requests.post(api_url, json=payload, timeout=REQUESTS_TIMEOUT)
        response.raise_for_status() # Raise HTTPError for bad responses (4xx or 5xx)
        logging.debug(f"Gotify notification sent successfully. Response: {response.status_code}")
    except requests.exceptions.RequestException as e:
        logging.error(f"Failed to send Gotify notification to {url}: {e}")
    except Exception as e:
        logging.error(f"An unexpected error occurred sending Gotify notification: {e}")

def send_uptime_kuma_ping(config: Dict[str, Any], success: bool, duration_s: float):
    """Sends a ping to the configured Uptime Kuma push URL."""
    if not config or not config.get('uptime_kuma'):
        logging.debug("Uptime Kuma push not configured or disabled, skipping ping.")
        return

    kuma_conf = config['uptime_kuma']
    base_push_url = kuma_conf['push_url']
    status = "up" if success else "down"
    msg = "OK" if success else "FAILED"
    # Format duration to milliseconds integer
    ping_ms = int(duration_s * 1000)

    # Use urlparse to safely add/replace query parameters
    url_parts = urllib.parse.urlparse(base_push_url)
    query = urllib.parse.parse_qs(url_parts.query)
    query['status'] = [status]
    query['msg'] = [msg]
    query['ping'] = [str(ping_ms)] # Add ping duration

    # Rebuild the URL
    # Encode the query parameters properly
    final_query_string = urllib.parse.urlencode(query, doseq=True)
    final_push_url = urllib.parse.urlunparse(url_parts._replace(query=final_query_string))

    try:
        logging.info(f"Sending Uptime Kuma ping to {final_push_url[:final_push_url.find('?')] if '?' in final_push_url else final_push_url} (status={status}, msg={msg}, ping={ping_ms}ms)")
        response = requests.get(final_push_url, timeout=UPTIME_KUMA_TIMEOUT)
        response.raise_for_status()
        logging.info(f"Uptime Kuma ping sent successfully (HTTP {response.status_code}).")
    except requests.exceptions.Timeout:
        logging.warning(f"Uptime Kuma ping timed out after {UPTIME_KUMA_TIMEOUT}s.")
    except requests.exceptions.RequestException as e:
        logging.warning(f"Failed to send Uptime Kuma ping: {e}")
    except Exception as e:
        logging.warning(f"An unexpected error occurred sending Uptime Kuma ping: {e}")


# --- Main Backup Logic ---
def main(config: Dict[str, Any]) -> int:
    """Main function to orchestrate the backup process."""
    start_time = datetime.now()
    script_hostname = os.uname().nodename # Get hostname for messages
    backup_base_dir = config['backup_base_dir']
    target_user = config['target_user']
    services_to_backup = config['services']
    gotify_config = config.get('gotify')
    gotify_notify_on: Set[str] = gotify_config['notify_on'] if gotify_config else set()
    gotify_priority: Dict[str, int] = gotify_config['priority'] if gotify_config else {}

    logging.info("Starting Docker named volume backup process...")

    # Send Start Notification (Gotify)
    if 'start' in gotify_notify_on:
        send_gotify_notification(
            config,
            title=f"Backup Started on {script_hostname}",
            message=f"Docker volume backup process initiated.\nBase Dir: {backup_base_dir}",
            priority=gotify_priority.get('start', 4)
        )

    script_exit_code = 0
    overall_backup_errors = 0

    # --- Initial Checks and Setup ---
    try:
        os.makedirs(backup_base_dir, exist_ok=True)
        logging.info(f"Base backup directory ensured: {backup_base_dir}")
    except OSError as e:
        logging.critical(f"CRITICAL ERROR: Failed to create base backup directory '{backup_base_dir}': {e}")
        # Send Fail Notification (if enabled for fail)
        if 'finish_fail' in gotify_notify_on:
             send_gotify_notification(
                 config,
                 title=f"Backup FAILED on {script_hostname}",
                 message=f"CRITICAL: Could not create base backup directory '{backup_base_dir}'.\nError: {e}",
                 priority=gotify_priority.get('finish_fail', 8)
             )
        # Send Uptime Kuma Failure Ping before exiting prematurely
        duration = datetime.now() - start_time
        send_uptime_kuma_ping(config, success=False, duration_s=duration.total_seconds())
        return 1 # Critical failure, exit immediately

    # Check user permissions early
    current_uid = os.geteuid()
    is_root = current_uid == 0
    try:
        docker_gid = grp.getgrnam("docker").gr_gid
        is_in_docker_group = docker_gid in os.getgroups()
    except KeyError:
        is_in_docker_group = False

    if not is_root and not is_in_docker_group:
        logging.warning(f"Script user (UID {current_uid}) is not root and not in the 'docker' group.")
        logging.warning(" -> This might lead to permission errors accessing Docker engine or volume data.")
        logging.warning(" -> Consider running with 'sudo' or adding the user to the 'docker' group.")

    if not is_root and target_user:
        if not SUDO_CMD:
             logging.warning(f"Script not run as root, and 'sudo' command not found. Final permission setting for '{target_user}' will likely fail.")
        else:
             # Check if sudo requires password (basic check, not foolproof)
             check_sudo = subprocess.run([SUDO_CMD, "-n", "true"], capture_output=True)
             if check_sudo.returncode != 0:
                 logging.warning(f"Script not run as root. Setting final permissions for '{target_user}' might require passwordless 'sudo' access for 'chown' and 'chmod'.")


    if not services_to_backup:
         logging.warning("No services configured to back up.")
         # Proceed to cleanup/final notification, but mark as potentially non-zero if expected services
         # script_exit_code = 1 # Or keep 0 if this is acceptable

    try:
        # --- Service Backup Loop ---
        for service_info in services_to_backup:
            logging.info(f"--- Processing backup for service: '{service_info.service_name}' ---")
            service_backup_errors = 0

            if not os.path.isfile(service_info.compose_file):
                logging.error(f"Compose file not found for service '{service_info.service_name}': {service_info.compose_file}. Skipping.")
                overall_backup_errors += 1
                script_exit_code = 1
                continue

            logging.info(f" -> Service: '{service_info.service_name}', Compose File: '{service_info.compose_file}'")

            was_running = False
            stop_successful = True

            if is_service_running(service_info.compose_file, service_info.service_name):
                logging.info(f" -> Service '{service_info.service_name}' is running. Will stop for backup.")
                was_running = True
                if not stop_container(service_info.compose_file, service_info.service_name):
                    logging.error(f"Failed to stop '{service_info.service_name}'. Skipping backup for this service to avoid data inconsistency.")
                    service_backup_errors += 1
                    stop_successful = False
                # else: stop_successful remains True
            else:
                logging.info(f" -> Service '{service_info.service_name}' is not running. Backing up volumes directly.")
                # stop_successful remains True

            # Proceed with volume backups only if stop was successful (or not needed)
            if stop_successful:
                if not service_info.volumes:
                    logging.info(f" -> No named volumes listed for '{service_info.service_name}'. Skipping volume backup step.")
                else:
                    logging.info(f" -> Processing volumes: {', '.join(service_info.volumes)}")
                    for volume_name in service_info.volumes:
                        if not backup_volume(volume_name, backup_base_dir, service_info.service_name):
                            logging.error(f"Backup failed for volume '{volume_name}' of service '{service_info.service_name}'.")
                            service_backup_errors += 1
            else:
                logging.info(f" -> Skipping volume backups for '{service_info.service_name}' due to earlier stop failure.")


            # Restart the service if it was running and stop was successful
            if was_running and stop_successful:
                logging.info(f" -> Attempting to restart service '{service_info.service_name}' as it was running before.")
                if not start_container(service_info.compose_file, service_info.service_name):
                    logging.error(f"Failed to restart '{service_info.service_name}' after backup! Manual check required.")
                    service_backup_errors += 1
            elif was_running and not stop_successful:
                 logging.warning(f" -> Service '{service_info.service_name}' was stopped due to errors and will NOT be restarted automatically.")
            # elif not was_running: # No need for log message here, handled implicitly


            if service_backup_errors == 0:
                logging.info(f" -> Backup process completed successfully for service '{service_info.service_name}'.")
            else:
                logging.error(f" -> Backup process completed with {service_backup_errors} ERRORS for service '{service_info.service_name}'.")
                overall_backup_errors += service_backup_errors
                script_exit_code = 1
            print("") # Blank line for readability

        # --- End of Service Loop ---
        logging.info("--- Docker volume backup process loop finished. ---")

        # --- Set Final Backup Permissions ---
        if overall_backup_errors > 0:
            logging.warning(f"Proceeding to set final permissions despite {overall_backup_errors} errors during the backup process.")

        # Pass target_user from loaded config
        if not set_backup_permissions(backup_base_dir, target_user):
            logging.error(f"Failed to set final ownership/permissions on '{backup_base_dir}'.")
            script_exit_code = 1 # Mark failure if permission setting fails
        # No else needed, success message is in set_backup_permissions


    except Exception as e:
        logging.critical(f"An unexpected critical error occurred during the backup process: {e}", exc_info=True)
        script_exit_code = 1
        overall_backup_errors += 1 # Count critical failure as an error
    finally:
        # --- Final Summary and Notification ---
        end_time = datetime.now()
        duration = end_time - start_time
        # Format duration nicely
        duration_str = str(duration).split('.')[0] # Remove microseconds

        logging.info("Running final tasks...")

        final_success = (script_exit_code == 0)

        if final_success:
            log_msg = "Backup completed successfully."
            if len(services_to_backup) == 0:
                 log_msg = "Backup script finished, but no services were configured."
            final_title = f"Backup Successful on {script_hostname}"
            final_message = f"{log_msg}\nDuration: {duration_str}\nBacked up {len(services_to_backup)} service(s)."
            final_priority = gotify_priority.get('finish_success', 5)
            notify_event = 'finish_success'
            logging.info(log_msg)
        else:
            log_msg = f"Backup process completed with {overall_backup_errors} total errors."
            final_title = f"Backup FAILED on {script_hostname}"
            final_message = f"{log_msg}\nDuration: {duration_str}\nPlease check the logs."
            final_priority = gotify_priority.get('finish_fail', 8)
            notify_event = 'finish_fail'
            logging.error(log_msg)

        logging.info(f"Total execution time: {duration_str}")

        # Send Final Gotify Notification (if applicable)
        if notify_event in gotify_notify_on:
            send_gotify_notification(config, final_title, final_message, final_priority)

        # --- Send Uptime Kuma Ping (Always attempt if configured)
        send_uptime_kuma_ping(config, success=final_success, duration_s=duration.total_seconds())

        return script_exit_code

# --- Script Entry Point ---
if __name__ == "__main__":
    # --- Argument Parsing ---
    parser = argparse.ArgumentParser(description="Backup Docker named volumes specified in a YAML config file.")
    parser.add_argument(
        "-c", "--config",
        default=DEFAULT_CONFIG_FILE,
        help=f"Path to the YAML configuration file (default: {DEFAULT_CONFIG_FILE})",
        metavar="FILE"
    )
    args = parser.parse_args()
    config_file_path = args.config

    # --- Basic Command Checks ---
    if not DOCKER_CMD:
        logging.critical("CRITICAL ERROR: 'docker' command not found. Please install Docker.")
        sys.exit(2) # Use distinct exit codes
    if not RSYNC_CMD:
        logging.critical("CRITICAL ERROR: 'rsync' command not found. Please install rsync.")
        sys.exit(2)

    # --- Load Configuration ---
    config = load_configuration(config_file_path)

    if config is None:
        # Critical errors already logged by load_configuration
        sys.exit(1)
    # backup_base_dir is validated inside load_configuration

    # --- Run Main Backup Logic ---
    exit_code = main(config)
    sys.exit(exit_code)