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
from typing import List, Dict, Optional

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

# --- Configuration ---

# Base directory for all volume backups
BACKUP_BASE_DIR = "/mnt/data/backup/docker-volumes"

# --- Backup File Permissions ---
# User to set read permissions for after backup is complete
TARGET_USER = "fumito"

# --- Constants ---
DOCKER_CMD = shutil.which("docker") or "docker" # Find docker executable
RSYNC_CMD = shutil.which("rsync") or "rsync"
SUDO_CMD = shutil.which("sudo") or "sudo"
REQUESTS_TIMEOUT = (10, 30) # connect_timeout, read_timeout
DEFAULT_CONFIG_FILE = "backup_config.yaml"

# --- Logging Setup ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# --- Data Structure for Services --- Modified: Removed container_name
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

# --- Function to parse YAML config file --- Modified: Use compose_dir, remove container_name
def parse_config(config_path: str) -> Optional[List[ServiceInfo]]:
    """Parses the YAML configuration file and returns a list of ServiceInfo objects."""
    logging.info(f"Loading configuration from: {config_path}")
    services_to_backup = []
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

    if not config_data or 'services' not in config_data:
        logging.error(f"Configuration file '{config_path}' is empty or missing the 'services' key.")
        return []

    if not isinstance(config_data['services'], list):
        logging.error(f"The 'services' key in '{config_path}' must contain a list.")
        return []

    for i, service_config in enumerate(config_data['services']):
        try:
            # Validate required keys - Removed container_name, changed to compose_dir
            required_keys = ['compose_dir', 'service_name', 'volumes']
            if not all(key in service_config for key in required_keys):
                 missing = [key for key in required_keys if key not in service_config]
                 logging.error(f"Service entry #{i+1} in '{config_path}' is missing required key(s): {', '.join(missing)}. Skipping.")
                 continue

            if not isinstance(service_config['volumes'], list):
                 logging.error(f"Service entry #{i+1} ('{service_config.get('service_name', 'N/A')}') in '{config_path}' has a 'volumes' key that is not a list. Skipping.")
                 continue

            # Get absolute path directly from config
            full_compose_dir = service_config['compose_dir']

            service_info = ServiceInfo(
                compose_dir=full_compose_dir, # Use directly
                service_name=service_config['service_name'],
                # container_name removed
                volumes=service_config['volumes']
            )
            services_to_backup.append(service_info)
            logging.debug(f"Loaded service config: {service_info}")

        except ValueError as e: # Catch validation errors from ServiceInfo constructor
            logging.error(f"Error processing service entry #{i+1} from '{config_path}': {e}. Skipping.")
        except Exception as e:
            logging.error(f"Unexpected error processing service entry #{i+1} from '{config_path}': {e}. Skipping.")

    logging.info(f"Successfully loaded {len(services_to_backup)} service configurations.")
    return services_to_backup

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
        # Log error only if check=True, otherwise it's expected behavior
        if check:
            logging.error(f"Command failed: {command_str} (Return Code: {e.returncode})")
            if e.stdout: logging.error(f" -> stdout: {e.stdout.strip()}")
            if e.stderr: logging.error(f" -> stderr: {e.stderr.strip()}")
            return None # Indicate failure when check=True caused exception
        else:
            logging.debug(f"Command finished with non-zero code (check=False): {command_str} (Return Code: {e.returncode})")
            return e # Return the CompletedProcess object even on failure if check=False
    except subprocess.TimeoutExpired:
        logging.error(f"Command timed out: {command_str}")
        return None
    except FileNotFoundError:
        logging.error(f"Command not found: {command[0]}. Is it installed and in PATH?")
        return None
    except Exception as e:
        logging.error(f"An unexpected error occurred running command '{command_str}': {e}")
        return None


def set_backup_permissions(base_dir: str, target_user: str) -> bool:
    """Sets ownership and read permissions on the backup directory using sudo."""
    logging.info(f"Setting ownership and read permissions for user '{target_user}' on backup directory: {base_dir}")

    # Check if base directory exists
    if not os.path.isdir(base_dir):
        logging.error(f"Base backup directory '{base_dir}' does not exist. Cannot set permissions.")
        return False

    # Check if target user exists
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

    # Change ownership recursively
    logging.info(f" -> Changing ownership recursively to {target_user}:{target_group} (requires sudo)...")
    chown_cmd = [SUDO_CMD, "chown", "-R", f"{target_user}:{target_group}", base_dir]
    if run_command(chown_cmd) is None:
        logging.error(f"Failed to change ownership of '{base_dir}'. Check sudo permissions or run script as root.")
        return False

    # Set permissions recursively
    logging.info(" -> Setting permissions recursively (User: rwX, Group/Other: rX)...")
    chmod_cmd = [SUDO_CMD, "chmod", "-R", "u=rwX,go=rX", base_dir]
    if run_command(chmod_cmd) is None:
         logging.error(f"Failed to set permissions on '{base_dir}'. Check sudo permissions.")
         return False

    logging.info(f"Permissions set successfully for '{base_dir}'.")
    return True

# Modified: Renamed and uses docker-compose ps
def is_service_running(compose_file: str, service_name: str) -> bool:
    """Checks if a specific service defined in a compose file is running."""
    if not os.path.isfile(compose_file):
        logging.error(f"Compose file '{compose_file}' not found. Cannot check status for service '{service_name}'.")
        return False # Treat as not running if compose file is missing

    cmd = [DOCKER_CMD, "compose", "-f", compose_file, "ps", "--filter", "status=running", "-q", service_name]
    result = run_command(cmd, check=False, capture_output=True) # Don't fail script, check output

    # Check=False means result could be a CalledProcessError object on failure
    if isinstance(result, subprocess.CalledProcessError):
        # docker-compose returns non-zero if service doesn't exist or other issues
        logging.warning(f"Command failed checking status for service '{service_name}' in '{compose_file}'. Assuming not running. Error: {result.stderr.strip()}")
        return False
    elif result is None:
        # run_command handles timeouts, file not found etc.
        logging.error(f"Failed to execute docker compose command for service '{service_name}'. Cannot determine status.")
        return False # Can't determine, assume not running for safety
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
    time.sleep(3) # Allow time for docker daemon to sync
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
    """Backs up a single named volume using rsync, placing it under the service_backup_name directory."""
    if not volume_name:
        logging.warning(f"Empty volume name provided for service '{service_backup_name}'. Skipping volume backup.")
        return True

    volume_host_path = get_volume_host_path(volume_name)
    if not volume_host_path:
        logging.error(f"Failed to get host path for volume '{volume_name}'. Skipping backup for this volume (service: '{service_backup_name}').")
        return False

    # Check if the source volume directory actually exists and is accessible
    if not os.path.isdir(volume_host_path):
        logging.error(f"Source volume path '{volume_host_path}' for volume '{volume_name}' (service: '{service_backup_name}') does not exist or is not accessible. Skipping.")
        if volume_host_path.startswith("/var/lib/docker/volumes") and os.geteuid() != 0:
             logging.warning(" -> This path often requires root privileges. Consider running the script with sudo.")
        return False

    # Use service_backup_name for the subdirectory - Modified
    destination_path = os.path.join(backup_base_dir, service_backup_name, volume_name)

    logging.info(f"Backing up volume '{volume_name}' (service: '{service_backup_name}') from '{volume_host_path}'")
    logging.info(f" -> Destination: '{destination_path}'")

    # Create destination directory if it doesn't exist
    try:
        os.makedirs(destination_path, exist_ok=True)
    except OSError as e:
        logging.error(f"Failed to create backup directory '{destination_path}': {e}")
        return False

    source_path_rsync = os.path.join(volume_host_path, '')

    # Use rsync for efficient backup
    # -a: archive mode (recursive, preserves permissions, times, etc.)
    # --delete: delete files in destination that don't exist in source
    # --exclude: exclude patterns (like Syncthing temp files)
    rsync_base_cmd = [
        RSYNC_CMD, "-a", "--delete",
        "--exclude", ".sync",
        "--exclude", "*/.sync",
        source_path_rsync, destination_path
    ]

    # Check if we need sudo for rsync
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

# --- Main Backup Logic ---

def main(services_to_backup: List[ServiceInfo]) -> int:
    """Main function to orchestrate the backup process."""
    start_time = datetime.now()
    logging.info("Starting Docker named volume backup process...")
    script_exit_code = 0
    overall_backup_errors = 0

    # --- Initial Checks and Setup ---
    try:
        os.makedirs(BACKUP_BASE_DIR, exist_ok=True)
        logging.info(f"Base backup directory ensured: {BACKUP_BASE_DIR}")
    except OSError as e:
        logging.critical(f"CRITICAL ERROR: Failed to create base backup directory '{BACKUP_BASE_DIR}': {e}")
        return 1

    # Check user permissions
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

    if not is_root and TARGET_USER:
        if not SUDO_CMD:
             logging.warning(f"Script not run as root, and 'sudo' command not found. Final permission setting for '{TARGET_USER}' will likely fail.")
        else:
             logging.warning(f"Script not run as root. Setting final permissions for '{TARGET_USER}' will require passwordless 'sudo' access for 'chown' and 'chmod'.")

    if not services_to_backup:
         logging.error("No service configurations loaded. Exiting.")
         return 1

    try:
        # --- Service Backup Loop ---
        for service_info in services_to_backup:
            # Use service_name for logging identification - Modified
            logging.info(f"--- Processing backup for service: '{service_info.service_name}' ---")
            service_backup_errors = 0

            # Validate compose file existence
            if not os.path.isfile(service_info.compose_file):
                logging.error(f"Compose file not found for service '{service_info.service_name}': {service_info.compose_file}. Skipping.")
                overall_backup_errors += 1
                script_exit_code = 1
                continue

            # Log service details - Modified
            logging.info(f" -> Service: '{service_info.service_name}', Compose File: '{service_info.compose_file}'")

            was_running = False
            stop_successful = True # Assume success if not running or stop not needed

            # Check if service is running using the new function - Modified
            if is_service_running(service_info.compose_file, service_info.service_name):
                logging.info(f" -> Service '{service_info.service_name}' is running. Will stop for backup.")
                was_running = True
                if not stop_container(service_info.compose_file, service_info.service_name):
                    logging.error(f"Failed to stop '{service_info.service_name}'. Skipping backup for this service to avoid data inconsistency.")
                    service_backup_errors += 1
                    stop_successful = False
                else:
                    stop_successful = True
            else:
                logging.info(f" -> Service '{service_info.service_name}' is not running. Backing up volumes directly.")
                stop_successful = True

            # Proceed with volume backups
            if stop_successful:
                if not service_info.volumes:
                    logging.info(f" -> No named volumes listed for '{service_info.service_name}'. Skipping volume backup step.")
                else:
                    logging.info(f" -> Processing volumes: {', '.join(service_info.volumes)}")
                    for volume_name in service_info.volumes:
                        # Pass service_name to backup_volume for directory structure - Modified
                        if not backup_volume(volume_name, BACKUP_BASE_DIR, service_info.service_name):
                            logging.error(f"Backup failed for volume '{volume_name}' of service '{service_info.service_name}'.")
                            service_backup_errors += 1
            else:
                logging.info(f" -> Skipping volume backups for '{service_info.service_name}' due to earlier stop failure.")


            # Restart the service if it was running and stop was successful
            restart_needed = was_running and stop_successful
            if restart_needed:
                logging.info(f" -> Attempting to restart service '{service_info.service_name}' as it was running before.")
                if not start_container(service_info.compose_file, service_info.service_name):
                    logging.error(f"Failed to restart '{service_info.service_name}' after backup! Manual check required.")
                    service_backup_errors += 1
            elif was_running and not stop_successful:
                 logging.warning(f" -> Service '{service_info.service_name}' was stopped due to errors and will NOT be restarted automatically.")
            elif not was_running:
                 logging.info(f" -> Service '{service_info.service_name}' was not running initially, leaving as is.")


            # Log service summary - Modified
            if service_backup_errors == 0:
                logging.info(f" -> Backup process completed successfully for service '{service_info.service_name}'.")
            else:
                logging.error(f" -> Backup process completed with {service_backup_errors} ERRORS for service '{service_info.service_name}'.")
                overall_backup_errors += service_backup_errors
                script_exit_code = 1
            print("") # Add a blank line for readability

        # --- End of Service Loop ---
        logging.info("--- Docker volume backup process loop finished. ---")

        # --- Set Final Backup Permissions ---
        if overall_backup_errors > 0:
            logging.warning(f"Proceeding to set final permissions despite {overall_backup_errors} errors during the backup process.")

        if TARGET_USER:
            if not set_backup_permissions(BACKUP_BASE_DIR, TARGET_USER):
                logging.error(f"Failed to set final ownership/permissions on '{BACKUP_BASE_DIR}' for user '{TARGET_USER}'.")
                script_exit_code = 1
            else:
                logging.info(f"Final permissions set successfully on '{BACKUP_BASE_DIR}' for user '{TARGET_USER}'.")
        else:
             logging.info("Skipping final permission setting as TARGET_USER is not defined.")


    except Exception as e:
        logging.critical(f"An unexpected critical error occurred during the backup process: {e}", exc_info=True)
        script_exit_code = 1
    finally:
        # --- Cleanup Actions ---
        logging.info("Running cleanup tasks...")

        end_time = datetime.now()
        duration = end_time - start_time
        logging.info(f"Backup script finished. Total execution time: {duration}")

        if script_exit_code == 0:
            logging.info("All backup operations completed successfully.")
        else:
            logging.error(f"Backup process completed with {overall_backup_errors} total errors.")

        return script_exit_code

# --- Script Entry Point ---
if __name__ == "__main__":
    # --- Argument Parsing ---
    parser = argparse.ArgumentParser(description="Backup Docker named volumes for specified services using docker-compose.")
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
        sys.exit(1)
    if not RSYNC_CMD:
        logging.critical("CRITICAL ERROR: 'rsync' command not found. Please install rsync.")
        sys.exit(1)

    # --- Load Configuration --- Modified: No COMPOSE_ROOT_DIR needed
    loaded_services = parse_config(config_file_path)

    if loaded_services is None:
        sys.exit(1)
    elif not loaded_services:
         logging.warning("Configuration loaded successfully, but no services were defined to back up.")
         sys.exit(0)

    exit_code = main(loaded_services)
    sys.exit(exit_code)
