#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Lars Vilhuber and contributors.
# Author(s): Lars Vilhuber
# Licensed under the BSD 3-Clause License; see the LICENSE file at the repository root.

"""
Box Folder Cleanup Script for AEA Data Editor

This script cleans up Box folders for completed Jira cases by:
1. Scanning the Box root folder for case folders (aearep-XXXX)
2. Querying jira_purge_query.py to check if cases are ready for purging
3. For ready cases:
   - Disabling the folder's upload link (file request), if one is recorded
   - Deleting data files (CSV, DTA, ZIP, etc.)
   - Moving the folder (with remaining documents) to the '1Completed' subfolder

Usage:
    # Process case inferred from current directory name (e.g., aearep-1234)
    python3 box_clean_folders.py

    # Process specific case (number or full name)
    python3 box_clean_folders.py 1234
    python3 box_clean_folders.py aearep-1234
    python3 box_clean_folders.py --case 1234

    # Skip confirmation prompt
    python3 box_clean_folders.py --yes

    # Process all ready cases
    python3 box_clean_folders.py --all

    # Test mode (dry run - no modifications)
    python3 box_clean_folders.py --test

    # Also post a restricted-data deletion notice to Jira and email dataeditor@aeapubs.org
    python3 box_clean_folders.py --all --email

    # Also delete the files the extension filter keeps (asks again per case)
    python3 box_clean_folders.py 1234 --force-delete

Environment Variables Required:
    Box Authentication:
        BOX_PRIVATE_JSON - Base64 encoded config JSON, or
        BOX_CONFIG_PATH - Directory containing *_config.json (default: ~/.config/box)
        BOX_ENTERPRISE_ID, BOX_PRIVATE_KEY_ID - Select {ENTERPRISE_ID}_{KEY_ID}_config.json
          when BOX_CONFIG_PATH holds several config files
        Variables not in the environment are read from ~/.envvars.

    Jira Authentication (for jira_purge_query.py, and for --email):
        JIRA_USERNAME - Your Jira email address
        JIRA_API_KEY - API token

    Optional overrides of box_config: BOX_FOLDER_PRIVATE

    Restricted-data deletion notice (--email), optional:
        DATAEDITOR_EMAIL_PASSWORD - Password for dataeditor@aeapubs.org, used if the
            1Password CLI ('op') is unavailable or has no session (e.g. when running remotely).
            Otherwise read from the 1Password item "Email for AEA Dataeditor" (field "password").
        DATAEDITOR_SMTP_HOST - SMTP host (default: mail.aeapubs.org)
        DATAEDITOR_SMTP_PORT - SMTP port (default: 587)
"""

import os
import sys
import argparse
import logging
import subprocess
import re
from datetime import datetime
from typing import List, Tuple, Optional, Dict

try:
    from boxsdk import Client
    from boxsdk.exception import BoxAPIException
    from boxsdk.object.folder import Folder
    from boxsdk.object.file import File
except ImportError:
    print("Error: boxsdk not installed. Install with: pip install boxsdk")
    sys.exit(1)

try:
    from boxsdk.auth.jwt_auth import JWTAuth
except ImportError:
    print("Error: boxsdk[jwt] not installed. Install with: pip install 'boxsdk[jwt]'")
    sys.exit(1)

try:
    import shutil
except ImportError:
    print("Error: shutil not available (should be in standard library)")
    sys.exit(1)

import smtplib
from email.mime.text import MIMEText

try:
    from jira import JIRA
    from jira.exceptions import JIRAError
except ImportError:
    print("Error: jira not installed. Install with: pip install jira")
    sys.exit(1)

from aea_editor_scripts import console
from aea_editor_scripts.jira_purge_query import find_last_revision, revision_chain
from aea_editor_scripts.jira_comment import automated
from aea_editor_scripts.jira_auth import JiraAuthError, connect
from aea_editor_scripts.box_auth import load_envvars, box_settings
from aea_editor_scripts import box_config
from aea_editor_scripts.box_config import COMPLETED_FOLDER, MANUSCRIPT_FIELD, RESTRICTED_SUBTASK_TYPE
from aea_editor_scripts.box_create_folder import find_restricted_subtask, recorded_file_request_id
from aea_editor_scripts import with_docs

# Configuration
JIRA_PURGE_QUERY_CMD = 'jira-purge-query'

# Restricted-data deletion notice (--email / -e)
WAS_DATA_DELETED_FIELD = 'Was data deleted?'

DATAEDITOR_EMAIL = 'dataeditor@aeapubs.org'
SMTP_HOST = os.environ.get('DATAEDITOR_SMTP_HOST', 'mail.aeapubs.org')
SMTP_PORT = int(os.environ.get('DATAEDITOR_SMTP_PORT', '587'))
OP_ITEM_EMAIL = os.environ.get('OP_ITEM_EMAIL', 'Email for AEA Dataeditor')
OP_EMAIL_PASSWORD_FIELD = os.environ.get('OP_EMAIL_PASSWORD_FIELD', 'password')

# File extensions for classification
DATA_FILE_EXTENSIONS = {
    '.csv', '.dta', '.zip', '.gz', '.tar', '.7z', '.rar',
    '.sas7bdat', '.sas7bcat', '.sd2', '.xpt',  # SAS
    '.rds', '.rdata', '.rda',  # R
    '.mat',  # MATLAB
    '.pkl', '.pickle',  # Python
    '.parquet', '.feather',  # Modern data formats
    '.db', '.sqlite', '.sql',  # Databases
    '.json', '.jsonl', '.ndjson',  # JSON data
    '.xml',  # XML data
    '.hdf5', '.h5',  # HDF5
    '.nc', '.nc4',  # NetCDF
    '.sav', '.por',  # SPSS
    '.xlsx', '.xls',  # Excel (often data)
}

DOCUMENT_EXTENSIONS = {
    '.pdf', '.docx', '.doc', '.txt', '.md', '.rtf',
    '.tex', '.bib', '.log', '.aux',  # LaTeX
    '.odt', '.ods',  # OpenDocument
    '.pptx', '.ppt',  # PowerPoint
}


class BoxCleanup:
    """Main class for Box folder cleanup operations."""
    
    def __init__(self, test_mode: bool = False, skip_jira: bool = False):
        """
        Initialize BoxCleanup.
        
        Args:
            test_mode: If True, perform dry run without modifications
            skip_jira: If True, skip Jira status checks (for testing)
        """
        self.test_mode = test_mode
        self.skip_jira = skip_jira
        self.client = None
        self.root_folder_id = None
        self.notify_deletion = False
        self.force_delete = False
        self._notify_jira_client = None
        self.stats = {
            'folders_found': 0,
            'folders_checked': 0,
            'folders_ready': 0,
            'folders_moved': 0,
            'files_deleted': 0,
            'bytes_deleted': 0,
            'errors': 0,
        }
        self.kept_files: List[Dict] = []
        self.skipped_folders: List[str] = []  # not ready for purge
        
        # Setup logging
        self._setup_logging()
        
    def _setup_logging(self):
        """Configure logging to both file and console."""
        log_format = '%(asctime)s - %(levelname)s - %(message)s'
        date_format = '%Y-%m-%d %H:%M:%S'

        # Create logger
        self.logger = logging.getLogger('box_cleanup')
        self.logger.setLevel(logging.DEBUG)

        # Console handler (INFO level)
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_formatter = logging.Formatter(log_format, date_format)
        console_handler.setFormatter(console_formatter)
        self.logger.addHandler(console_handler)
        
        # File handler (DEBUG level)
        log_filename = f'box_cleanup_{datetime.now().strftime("%Y%m%d_%H%M%S")}.log'
        file_handler = logging.FileHandler(log_filename)
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter(log_format, date_format)
        file_handler.setFormatter(file_formatter)
        self.logger.addHandler(file_handler)
        
        mode_str = "[TEST MODE] " if self.test_mode else ""
        self.logger.info(f"{mode_str}Box Cleanup Script Started")
        self.logger.info(f"Log file: {log_filename}")
        
    def authenticate_box(self) -> Client:
        """
        Authenticate to Box using JWT.
        
        Returns:
            Authenticated Box client
            
        Raises:
            SystemExit if authentication fails
        """
        self.logger.info("Authenticating to Box...")
        
        load_envvars()

        self.root_folder_id = box_config.root_folder_id()

        settings = box_settings(self.logger)
        try:
            auth = JWTAuth.from_settings_dictionary(settings)
            self.client = Client(auth)

            # Test authentication
            user = self.client.user().get()
            print(f"✓ Authenticated as: {user.name}")
            return self.client

        except Exception as e:
            self.logger.error(f"Failed to authenticate with Box: {e}")
            sys.exit(1)
    
    def find_case_folders(self, specific_case: Optional[str] = None) -> List[Tuple[str, str, str]]:
        """
        Find case folders in the Box root folder.
        
        Args:
            specific_case: If provided, only return this specific case number
            
        Returns:
            List of tuples: [(folder_id, folder_name, case_number), ...]
        """
        self.logger.info(f"Scanning root folder {self.root_folder_id} for case folders...")
        
        case_pattern = re.compile(r'^aearep-(\d+)$', re.IGNORECASE)
        case_folders = []
        
        try:
            root_folder = self.client.folder(self.root_folder_id)
            items = root_folder.get_items(limit=1000, offset=0, fields=['id', 'name', 'type'])
            
            for item in items:
                if item.type == 'folder':
                    match = case_pattern.match(item.name)
                    if match:
                        case_number = match.group(1)
                        
                        # Filter by specific case if requested
                        if specific_case and case_number != specific_case:
                            continue
                            
                        case_folders.append((item.id, item.name, case_number))
                        self.logger.debug(f"Found case folder: {item.name} (ID: {item.id})")
            
            self.stats['folders_found'] = len(case_folders)
            self.logger.info(f"Found {len(case_folders)} case folder(s)")
            
            # Sort by case number
            case_folders.sort(key=lambda x: int(x[2]))
            
            return case_folders
            
        except BoxAPIException as e:
            self.logger.error(f"Error accessing Box folder: {e}")
            sys.exit(1)
    
    def check_jira_purge_status(self, case_number: str, verbose: bool = False) -> Tuple[bool, str]:
        """
        Check if a case is ready for purging using jira_purge_query.py.
        
        Args:
            case_number: Case number (just the digits)
            verbose: If True, return full output from jira_purge_query.py
            
        Returns:
            Tuple of (is_ready: bool, output: str)
        """
        if self.skip_jira:
            self.logger.warning(f"Skipping Jira check for aearep-{case_number} (--skip-jira-check)")
            return True, "Skipped (--skip-jira-check)"
            
        # Check if jira-purge-query command is available
        if not shutil.which(JIRA_PURGE_QUERY_CMD):
            self.logger.error(f"'{JIRA_PURGE_QUERY_CMD}' command not found. Please install aea-editor-scripts package.")
            sys.exit(1)
        
        try:
            # Run jira-purge-query (quiet mode unless verbose requested)
            args = [JIRA_PURGE_QUERY_CMD]
            if not verbose:
                args.append('-q')
            args.append(f'aearep-{case_number}')
            
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding='utf-8',
                timeout=30
            )
            
            # Exit code 0 means ready for purge
            is_ready = result.returncode == 0
            
            # Get output (stdout or stderr)
            output = result.stdout.strip() if result.stdout else result.stderr.strip()
            
            if not verbose:
                if is_ready:
                    self.logger.debug(f"Jira status: aearep-{case_number} is READY for purge")
                else:
                    self.logger.debug(f"Jira status: aearep-{case_number} is NOT ready for purge")
                    if result.stderr:
                        self.logger.debug(f"  Error output: {result.stderr.strip()}")
            
            return is_ready, output
            
        except subprocess.TimeoutExpired:
            self.logger.error(f"Timeout checking Jira status for aearep-{case_number}")
            return False, "Timeout"
        except Exception as e:
            self.logger.error(f"Error checking Jira status for aearep-{case_number}: {e}")
            return False, str(e)
    
    def classify_files_recursive(self, folder: Folder) -> Tuple[List[Dict], List[Dict]]:
        """
        Recursively classify files in a folder and its subfolders.
        
        Args:
            folder: Box Folder object
            
        Returns:
            Tuple of (data_files, document_files) where each is a list of dicts with:
                {'id': file_id, 'name': file_name, 'size': file_size, 'path': relative_path}
        """
        data_files = []
        document_files = []
        
        def recurse_folder(current_folder: Folder, path_prefix: str = ""):
            """Recursively process folders."""
            try:
                items = current_folder.get_items(limit=1000, fields=['id', 'name', 'type', 'size'])
                
                for item in items:
                    item_path = f"{path_prefix}/{item.name}"
                    
                    if item.type == 'file':
                        # Get file extension
                        _, ext = os.path.splitext(item.name.lower())
                        
                        file_info = {
                            'id': item.id,
                            'name': item.name,
                            'size': item.size,
                            'path': item_path
                        }
                        
                        if ext in DATA_FILE_EXTENSIONS:
                            data_files.append(file_info)
                            self.logger.debug(f"  Data file: {item_path} ({self._format_size(item.size)})")
                        elif ext in DOCUMENT_EXTENSIONS:
                            document_files.append(file_info)
                            self.logger.debug(f"  Document: {item_path} ({self._format_size(item.size)})")
                        else:
                            # Unknown extension - log it but don't delete
                            self.logger.debug(f"  Unknown type: {item_path} ({self._format_size(item.size)}) - will keep")
                            document_files.append(file_info)
                    
                    elif item.type == 'folder':
                        # Recursively process subfolder
                        self.logger.debug(f"  Entering subfolder: {item_path}")
                        subfolder = self.client.folder(item.id)
                        recurse_folder(subfolder, item_path)
                        
            except BoxAPIException as e:
                self.logger.error(f"Error accessing folder {path_prefix}: {e}")
        
        # Start recursion
        recurse_folder(folder)
        
        return data_files, document_files
    
    def delete_data_files(self, data_files: List[Dict]) -> int:
        """
        Delete data files from Box.
        
        Args:
            data_files: List of file dicts with 'id', 'name', 'size', 'path'
            
        Returns:
            Number of files successfully deleted
        """
        return len(self.delete_files(data_files))

    def delete_files(self, files: List[Dict]) -> set:
        """
        Delete files from Box (or log what would be deleted in test mode).

        Args:
            files: List of file dicts with 'id', 'name', 'size', 'path'

        Returns:
            IDs of the files successfully deleted
        """
        deleted_ids = set()
        deleted_bytes = 0

        for file_info in files:
            file_id = file_info['id']
            file_name = file_info['name']
            file_size = file_info['size']
            file_path = file_info['path']
            
            if self.test_mode:
                self.logger.info(f"  [DRY RUN] Would delete: {file_path} ({self._format_size(file_size)})")
                deleted_ids.add(file_id)
                deleted_bytes += file_size
            else:
                try:
                    file_obj = self.client.file(file_id)
                    file_obj.delete()
                    self.logger.info(f"  Deleted: {file_path} ({self._format_size(file_size)})")
                    deleted_ids.add(file_id)
                    deleted_bytes += file_size
                except BoxAPIException as e:
                    self.logger.error(f"  Failed to delete {file_path}: {e}")
                    self.stats['errors'] += 1
        
        self.stats['files_deleted'] += len(deleted_ids)
        self.stats['bytes_deleted'] += deleted_bytes

        return deleted_ids
    
    def disable_file_request(self, folder_id: str, folder_name: str):
        """
        Deactivate the folder's upload link (file request), so authors can no longer
        add files. The Box API cannot list a folder's file requests; the ID is the one
        aea-box-create-folder recorded in the folder description.
        """
        try:
            description = self.client.folder(folder_id).get(fields=['description']).description
        except BoxAPIException as e:
            self.logger.error(f"  Could not read the description of {folder_name}: {e}")
            self.stats['errors'] += 1
            return
        request_id = recorded_file_request_id(description)
        if not request_id:
            self.logger.info("  No upload link recorded on the folder - disable any in the Box web interface")
            return
        if self.test_mode:
            self.logger.info(f"  [DRY RUN] Would disable upload link (file request {request_id})")
            return
        try:
            self.client.file_request(request_id).update_info(data={'status': 'inactive'})
            print(f"  ✓ Disabled upload link (file request {request_id})")
        except BoxAPIException as e:
            self.logger.error(f"  Failed to disable upload link (file request {request_id}): {e}")
            self.stats['errors'] += 1

    def get_or_create_completed_folder(self) -> Optional[str]:
        """
        Get or create the '1Completed' folder in the root.
        
        Returns:
            Folder ID of '1Completed' folder, or None if in test mode and doesn't exist
        """
        try:
            root_folder = self.client.folder(self.root_folder_id)
            items = root_folder.get_items(limit=1000, fields=['id', 'name', 'type'])
            
            # Search for existing 1Completed folder
            for item in items:
                if item.type == 'folder' and item.name == COMPLETED_FOLDER:
                    self.logger.debug(f"Found existing '1Completed' folder (ID: {item.id})")
                    return item.id
            
            # Not found - create it
            if self.test_mode:
                self.logger.info("[DRY RUN] Would create '1Completed' folder")
                return None
            else:
                self.logger.info("Creating '1Completed' folder...")
                completed_folder = root_folder.create_subfolder(COMPLETED_FOLDER)
                print(f"✓ Created '1Completed' folder (ID: {completed_folder.id})")
                return completed_folder.id
                
        except BoxAPIException as e:
            self.logger.error(f"Error with '1Completed' folder: {e}")
            if not self.test_mode:
                sys.exit(1)
            return None
    
    def move_folder_to_completed(self, folder_id: str, folder_name: str, 
                                  completed_folder_id: Optional[str]) -> bool:
        """
        Move a case folder to the '1Completed' folder.
        
        Args:
            folder_id: ID of folder to move
            folder_name: Name of folder (for logging)
            completed_folder_id: ID of '1Completed' folder
            
        Returns:
            True if successful, False otherwise
        """
        if self.test_mode:
            self.logger.info(f"  [DRY RUN] Would move folder '{folder_name}' to '1Completed'")
            return True
            
        if not completed_folder_id:
            self.logger.error(f"Cannot move folder '{folder_name}': '1Completed' folder not available")
            return False
        
        try:
            folder = self.client.folder(folder_id)
            completed_folder = self.client.folder(completed_folder_id)
            
            # Move the folder
            folder.move(completed_folder)
            print(f"  ✓ Moved folder '{folder_name}' to '1Completed'")
            return True
            
        except BoxAPIException as e:
            if 'item_name_in_use' in str(e).lower():
                self.logger.warning(f"  Folder '{folder_name}' already exists in '1Completed' - skipping")
                return False
            else:
                self.logger.error(f"  Failed to move folder '{folder_name}': {e}")
                self.stats['errors'] += 1
                return False
    
    def process_case_folder(self, folder_id: str, folder_name: str, 
                           case_number: str, completed_folder_id: Optional[str]) -> bool:
        """
        Process a single case folder: check Jira status, delete data files, move to completed.
        
        Args:
            folder_id: Box folder ID
            folder_name: Folder name (e.g., 'aearep-1234')
            case_number: Case number (just digits)
            completed_folder_id: ID of '1Completed' folder
            
        Returns:
            True if folder was processed (ready for purge), False otherwise
        """
        self.logger.info(f"\n{'='*60}")
        self.logger.info(f"Processing: {folder_name}")
        self.logger.info(f"{'='*60}")
        
        self.stats['folders_checked'] += 1
        
        # Check Jira status
        is_ready, _ = self.check_jira_purge_status(case_number)
        if not is_ready:
            self.skipped_folders.append(folder_name)
            print(f"  ✗ Not ready for purge - skipping")
            return False
        
        self.stats['folders_ready'] += 1
        print(f"  ✓ Ready for purge")
        
        # Get folder contents and classify files
        self.logger.info(f"  Scanning folder contents...")
        folder = self.client.folder(folder_id)
        data_files, document_files = self.classify_files_recursive(folder)
        
        self.logger.info(f"  Found {len(data_files)} data file(s) to delete")
        self._log_extension_summary(data_files)
        self.logger.info(f"  Found {len(document_files)} document(s) to keep")
        self._log_extension_summary(document_files)
        
        self.disable_file_request(folder_id, folder_name)

        # Move folder to 1Completed FIRST (before deleting files)
        # This ensures the folder is archived even if deletion fails
        self.logger.info(f"  Moving folder to '1Completed'...")
        move_success = self.move_folder_to_completed(folder_id, folder_name, completed_folder_id)
        
        if not move_success:
            self.logger.warning(f"  Failed to move folder - skipping file deletion for safety")
            return False
        
        self.stats['folders_moved'] += 1
        
        # Delete data files (now that folder is safely in 1Completed)
        if data_files:
            self.logger.info(f"  Deleting data files from moved folder...")
            deleted = self.delete_data_files(data_files)
            total_size = sum(f['size'] for f in data_files)
            print(f"  ✓ Deleted {deleted}/{len(data_files)} data files ({self._format_size(total_size)})")
        else:
            self.logger.info(f"  No data files to delete")

        if document_files and self.force_delete:
            document_files = self._force_delete_kept_files(document_files)

        self.kept_files.extend(document_files)

        if self.notify_deletion:
            self.notify_restricted_data_deletion(case_number, folder_name)

        return True

    @staticmethod
    def _summarize_by_extension(files: List[Dict]) -> List[Tuple[str, int, int]]:
        """Group files by lowercase extension: [(ext, count, bytes), ...], largest total first."""
        summary: Dict[str, List[int]] = {}
        for f in files:
            ext = os.path.splitext(f['name'].lower())[1] or '(none)'
            entry = summary.setdefault(ext, [0, 0])
            entry[0] += 1
            entry[1] += f['size']
        return sorted(((ext, n, size) for ext, (n, size) in summary.items()),
                      key=lambda x: (-x[2], x[0]))

    def _log_extension_summary(self, files: List[Dict], indent: str = "    "):
        """Log file counts and sizes by extension."""
        for ext, count, size in self._summarize_by_extension(files):
            self.logger.info(f"{indent}{ext:<12} {count:>6} file(s)  {self._format_size(size):>12}")

    def _force_delete_kept_files(self, files: List[Dict]) -> List[Dict]:
        """
        List the files kept by the extension filter and, after confirmation, delete them (--force-delete).

        Returns:
            The files that remain (all of them if deletion was declined)
        """
        total = sum(f['size'] for f in files)
        print(f"  --force-delete: the following {len(files)} file(s) would also be deleted:")
        for f in sorted(files, key=lambda f: f['path']):
            print(f"    {f['path']} ({self._format_size(f['size'])})")

        if not self.test_mode:
            response = input(f"  Delete these {len(files)} file(s) ({self._format_size(total)}) as well? [y/N]: ")
            if response.lower() not in ['y', 'yes']:
                self.logger.info("  Kept remaining files")
                return files

        deleted_ids = self.delete_files(files)
        verb = "Would delete" if self.test_mode else "✓ Deleted"
        print(f"  {verb} {len(deleted_ids)}/{len(files)} remaining files")
        return [f for f in files if f['id'] not in deleted_ids]

    def _connect_jira_for_notify(self) -> JIRA:
        """Authenticate to Jira for the restricted-data deletion notice (--email)."""
        if self._notify_jira_client:
            return self._notify_jira_client

        jira_username = os.environ.get('JIRA_USERNAME')
        jira_api_key = os.environ.get('JIRA_API_KEY')
        if not jira_username or not jira_api_key:
            self.logger.error("JIRA_USERNAME and JIRA_API_KEY environment variables required for --email")
            sys.exit(1)

        try:
            self._notify_jira_client, _ = connect(jira_username, jira_api_key)
            return self._notify_jira_client
        except (JIRAError, JiraAuthError) as e:
            self.logger.error(f"Failed to authenticate to Jira for --email: {e}")
            sys.exit(1)

    def _find_last_revision_issue(self, jira, issue_key: str) -> str:
        """Walk the 'is revised by' link chain to the last (most recent) issue."""
        return find_last_revision(jira, issue_key)

    def _get_email_password(self) -> Optional[str]:
        """Get the dataeditor@aeapubs.org mailbox password from 1Password, falling back to an env var."""
        if shutil.which('op'):
            try:
                result = subprocess.run(
                    ['op', 'item', 'get', OP_ITEM_EMAIL, '--fields', f'label={OP_EMAIL_PASSWORD_FIELD}', '--reveal'],
                    capture_output=True, text=True, timeout=15, check=True,
                )
                password = result.stdout.strip()
                if password:
                    return password
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                self.logger.debug(f"Could not read email password from 1Password: {e}")

        return os.environ.get('DATAEDITOR_EMAIL_PASSWORD')

    @staticmethod
    def _build_internal_comment(case_number: str, folder_name: str) -> str:
        return (
            f"Box data for {folder_name} has been deleted as part of routine cleanup.\n\n"
            f"Please also delete any offline/local copies of this data you may have.\n\n"
            f"To undelete within the next 30 days, run:\n"
            f"  aea-box-recover-files --case {case_number} --days 30"
        )

    @staticmethod
    def _build_deletion_email(subtask_key: str, manuscript_number: str) -> Tuple[str, str]:
        subject = f"Confirmation of Restricted Data Deletion ({subtask_key} / {manuscript_number})"
        body = (
            f'[EDITOR\'S NOTE: Forward this email to the author of {manuscript_number}, replacing '
            f'"Dr. Author" and "[Manuscript Title]" below with the actual name and title. '
            f'Delete this note before sending.]\n\n'
            f"Dear Dr. Author,\n\n"
            f'This email is to confirm that we have deleted the restricted access data for '
            f'"[Manuscript Title]" from our workspaces. Your deposit is being moved along in the '
            f"publication process.\n\n"
            f"Best,\n"
            f"AEA Data Editor"
        )
        return subject, body

    def _send_deletion_email(self, subject: str, body: str) -> bool:
        """Send the deletion-confirmation email to dataeditor@aeapubs.org for manual forwarding."""
        password = self._get_email_password()
        if not password:
            self.logger.error(
                "Could not obtain dataeditor@aeapubs.org mailbox password (1Password 'op' unavailable "
                "and DATAEDITOR_EMAIL_PASSWORD not set) - skipping email send"
            )
            return False

        msg = MIMEText(body)
        msg['Subject'] = subject
        msg['From'] = DATAEDITOR_EMAIL
        msg['To'] = DATAEDITOR_EMAIL

        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
                smtp.starttls()
                smtp.login(DATAEDITOR_EMAIL, password)
                smtp.send_message(msg)
            return True
        except (smtplib.SMTPException, OSError) as e:
            self.logger.error(f"Failed to send deletion-confirmation email: {e}")
            return False

    @staticmethod
    def _print_email_fallback(subject: str, body: str):
        """Print the deletion-confirmation email so it can be copied into a mail client by hand."""
        print(f"\n{'='*60}")
        print("Could not send the deletion-confirmation email automatically.")
        print(f"Copy the text below into an email from {DATAEDITOR_EMAIL}:")
        print(f"{'='*60}")
        print(f"To: {DATAEDITOR_EMAIL}")
        print(f"Subject: {subject}")
        print()
        print(body)
        print(f"{'='*60}\n")

    def notify_restricted_data_deletion(self, case_number: str, folder_name: str):
        """
        Post an internal Jira deletion notice and send an author-facing confirmation email,
        for cases that requested restricted-access data. No-op if no such subtask is found.
        """
        jira = self._connect_jira_for_notify()
        case_key = f"aearep-{case_number}"

        last_issue_key = self._find_last_revision_issue(jira, case_key)
        subtask, _ = find_restricted_subtask(jira, revision_chain(jira, last_issue_key))

        if not subtask:
            self.logger.debug(f"No '{RESTRICTED_SUBTASK_TYPE}' subtask found for {last_issue_key} - skipping deletion notice")
            return

        last_issue = jira.issue(last_issue_key)
        field_map = {f['name']: f['id'] for f in jira.fields()}
        manuscript_number = getattr(last_issue.fields, field_map.get(MANUSCRIPT_FIELD, ''), None) or last_issue_key

        comment = automated(self._build_internal_comment(case_number, folder_name))
        subject, body = self._build_deletion_email(subtask.key, manuscript_number)

        if self.test_mode:
            self.logger.info(f"  [DRY RUN] Would comment on {last_issue_key} and {subtask.key}:")
            self.logger.info(f"    {comment}")
            self.logger.info(f"  [DRY RUN] Would set '{WAS_DATA_DELETED_FIELD}' = Yes on {last_issue_key}")
            self.logger.info(f"  [DRY RUN] Would email '{subject}' to {DATAEDITOR_EMAIL}")
            return

        try:
            jira.add_comment(last_issue_key, comment)
            jira.add_comment(subtask.key, comment)

            field_id = field_map.get(WAS_DATA_DELETED_FIELD)
            if field_id:
                last_issue.update(fields={field_id: {'value': 'Yes'}})
            else:
                self.logger.warning(f"Jira field '{WAS_DATA_DELETED_FIELD}' not found - could not set it")
        except JIRAError as e:
            self.logger.error(f"Failed to post deletion notice to Jira: {e}")
            self.stats['errors'] += 1

        if self._send_deletion_email(subject, body):
            print(f"  ✓ Sent deletion-confirmation email to {DATAEDITOR_EMAIL} (forward to author)")
        else:
            self.stats['errors'] += 1
            self._print_email_fallback(subject, body)

    def list_cases(self, specific_case: Optional[str] = None):
        """
        List all cases and their Jira status without making any changes.
        
        Args:
            specific_case: If provided, only list this specific case number
        """
        # Authenticate
        self.authenticate_box()
        
        # Find case folders
        case_folders = self.find_case_folders(specific_case)
        
        if not case_folders:
            self.logger.warning("No case folders found")
            return
        
        self.logger.info(f"\nChecking Jira status for {len(case_folders)} case(s)...\n")
        
        # Check each case
        ready_count = 0
        for folder_id, folder_name, case_number in case_folders:
            # Check Jira status with verbose output
            is_ready, output = self.check_jira_purge_status(case_number, verbose=True)
            
            # Print the output from jira_purge_query.py
            if output:
                print(output)
            
            if is_ready:
                ready_count += 1
        
        # Summary
        print(f"\n{'='*60}")
        print(f"Summary: {ready_count}/{len(case_folders)} case(s) ready for purge")
        print(f"{'='*60}")
    
    def run(self, specific_case: Optional[str] = None, auto_confirm: bool = False,
            notify_email: bool = False, force_delete: bool = False):
        """
        Main execution method.

        Args:
            specific_case: If provided, only process this case number
            auto_confirm: If True, skip confirmation prompt
            notify_email: If True, post the restricted-data deletion notice to Jira and
                email dataeditor@aeapubs.org for eligible cases, without prompting
            force_delete: If True, offer to delete the files the extension filter keeps,
                with a per-case confirmation once they are listed (not skipped by auto_confirm)
        """
        self.notify_deletion = notify_email
        self.force_delete = force_delete

        # Authenticate
        self.authenticate_box()
        
        # Verify jira-purge-query command is available (unless skipping Jira checks)
        if not self.skip_jira and not shutil.which(JIRA_PURGE_QUERY_CMD):
            self.logger.error(f"'{JIRA_PURGE_QUERY_CMD}' command not found. Please install aea-editor-scripts package.")
            sys.exit(1)
        
        # Find case folders
        case_folders = self.find_case_folders(specific_case)
        
        if not case_folders:
            self.logger.warning("No case folders found")
            return
        
        # Confirmation prompt (unless --yes or --test)
        if not auto_confirm and not self.test_mode:
            if len(case_folders) == 1:
                folder_name = case_folders[0][1]
                response = input(f"Process folder '{folder_name}'? [y/N]: ")
            elif len(case_folders) > 10:
                response = input(f"Process {len(case_folders)} folders? This may take a while. [y/N]: ")
            else:
                response = input(f"Process {len(case_folders)} folders? [y/N]: ")

            if response.lower() not in ['y', 'yes']:
                self.logger.info("Cancelled by user")
                return

            if not notify_email:
                notify_response = input(
                    "Also notify author of restricted-data deletion (Jira comment + email) "
                    "for eligible cases? [y/N]: "
                )
                self.notify_deletion = notify_response.lower() in ['y', 'yes']

        # Get or create 1Completed folder
        completed_folder_id = self.get_or_create_completed_folder()
        
        # Process each case folder
        for folder_id, folder_name, case_number in case_folders:
            try:
                self.process_case_folder(folder_id, folder_name, case_number, completed_folder_id)
            except Exception as e:
                self.logger.error(f"Unexpected error processing {folder_name}: {e}")
                self.stats['errors'] += 1
                continue
        
        # Print summary
        self._print_summary()
    
    def _print_summary(self):
        """Print execution summary."""
        self.logger.info(f"\n{'='*60}")
        self.logger.info("SUMMARY")
        self.logger.info(f"{'='*60}")
        self.logger.info(f"Folders found:          {self.stats['folders_found']}")
        self.logger.info(f"Folders checked:        {self.stats['folders_checked']}")
        self.logger.info(f"Folders ready to purge: {self.stats['folders_ready']}")
        self.logger.info(f"Folders skipped:        {len(self.skipped_folders)}")
        self.logger.info(f"Folders moved:          {self.stats['folders_moved']}")
        self.logger.info(f"Data files deleted:     {self.stats['files_deleted']}")
        self.logger.info(f"Total bytes deleted:    {self._format_size(self.stats['bytes_deleted'])}")
        kept_bytes = sum(f['size'] for f in self.kept_files)
        self.logger.info(f"Files not deleted:      {len(self.kept_files)} ({self._format_size(kept_bytes)})")
        self._log_extension_summary(self.kept_files, indent="  ")
        self.logger.info(f"Errors:                 {self.stats['errors']}")
        
        if self.test_mode:
            self.logger.info(f"\n[TEST MODE] No actual changes were made")

        # Last, so that it is not lost above the summary
        if self.skipped_folders:
            self.logger.warning(f"✗ Not ready for purge - skipped: {', '.join(self.skipped_folders)}")
    
    @staticmethod
    def _format_size(size_bytes: int) -> str:
        """Format bytes as human-readable size."""
        size = float(size_bytes)
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if size < 1024.0:
                return f"{size:.2f} {unit}"
            size /= 1024.0
        return f"{size:.2f} PB"


def _normalize_case(case_input: str) -> Optional[str]:
    """
    Normalize a case argument to a digit-only string.

    Accepts '1234' or 'aearep-1234' (case-insensitive).
    Returns the digit portion, or None if the format is unrecognized.
    """
    s = case_input.strip()
    m = re.match(r'^aearep-(\d+)$', s, re.IGNORECASE)
    if m:
        return m.group(1)
    if s.isdigit():
        return s
    return None


def main():
    """Main entry point."""
    console.ensure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description=with_docs('Clean up Box folders for completed Jira cases'),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Process case inferred from current directory (e.g., when inside aearep-1234/)
  %(prog)s

  # Process a specific case (number or full name)
  %(prog)s 1234
  %(prog)s aearep-1234
  %(prog)s --case 1234

  # Skip confirmation prompt
  %(prog)s --yes

  # Process all ready cases
  %(prog)s --all

  # Test mode (dry run - no modifications)
  %(prog)s --test

  # Also post a restricted-data deletion notice to Jira and email dataeditor@aeapubs.org
  %(prog)s --all --email

  # Also delete the files the extension filter keeps (asks again per case)
  %(prog)s 1234 --force-delete

Environment Variables Required:
  Box Authentication:
    BOX_PRIVATE_JSON - Base64 encoded config JSON, or
    BOX_CONFIG_PATH - Directory containing *_config.json (default: ~/.config/box)
    BOX_ENTERPRISE_ID, BOX_PRIVATE_KEY_ID - Select {ENTERPRISE_ID}_{KEY_ID}_config.json
      when BOX_CONFIG_PATH holds several config files
    Variables not in the environment are read from ~/.envvars.

  Jira Authentication (also used by --email):
    JIRA_USERNAME - Your Jira email address
    JIRA_API_KEY - API token

  Optional overrides of box_config: BOX_FOLDER_PRIVATE

  Restricted-data deletion notice (--email), optional:
    DATAEDITOR_EMAIL_PASSWORD - fallback if 1Password CLI ('op') is unavailable
    DATAEDITOR_SMTP_HOST - default: mail.aeapubs.org
    DATAEDITOR_SMTP_PORT - default: 587
"""
    )

    parser.add_argument(
        'case',
        nargs='?',
        metavar='CASE',
        help='Case to process: digits (1234) or full name (aearep-1234). '
             'Defaults to current directory name when omitted.'
    )

    parser.add_argument(
        '--case',
        type=str,
        metavar='CASE',
        dest='case_opt',
        help='Case to process: digits (1234) or full name (aearep-1234)'
    )

    parser.add_argument(
        '--all',
        action='store_true',
        help='Process all ready cases (overrides case detection from current directory)'
    )

    parser.add_argument(
        '--test',
        action='store_true',
        help='Test mode: show what would be done without making changes'
    )

    parser.add_argument(
        '--list',
        action='store_true',
        help='List cases and their Jira status without making any changes'
    )

    parser.add_argument(
        '--yes', '-y',
        action='store_true',
        help='Skip confirmation prompt'
    )

    parser.add_argument(
        '--skip-jira-check',
        action='store_true',
        help='Skip Jira status checks (process all folders found) - for testing only'
    )

    parser.add_argument(
        '--email', '-e',
        action='store_true',
        help="For eligible cases (restricted-access data requested), post a deletion notice "
             "to Jira and email dataeditor@aeapubs.org for forwarding to the author. "
             "Without this flag, you'll be prompted interactively instead."
    )

    parser.add_argument(
        '--force-delete',
        action='store_true',
        help='Also delete files the extension filter keeps (documents, unknown types). '
             'For each case, the kept files are listed and deletion is confirmed '
             'separately; --yes does not skip this confirmation.'
    )

    args = parser.parse_args()

    # Resolve which case(s) to process
    case_input = args.case or args.case_opt
    specific_case: Optional[str] = None

    if args.all:
        specific_case = None
    elif case_input:
        specific_case = _normalize_case(case_input)
        if specific_case is None:
            print(f"Error: unrecognized case format '{case_input}'.")
            print("Use a number (e.g., 1234) or the full name (e.g., aearep-1234).")
            sys.exit(1)
    else:
        # Default: infer from the current working directory name
        cwd_name = os.path.basename(os.getcwd())
        m = re.match(r'^aearep-(\d+)$', cwd_name, re.IGNORECASE)
        if m:
            specific_case = m.group(1)
        else:
            parser.print_help()
            print(f"\nError: current directory '{cwd_name}' is not an aearep-NNNN folder.")
            print("Specify a case (e.g., 1234 or aearep-1234) or use --all to process all cases.")
            sys.exit(1)

    # Create cleanup instance
    cleanup = BoxCleanup(test_mode=args.test, skip_jira=args.skip_jira_check)

    try:
        if args.list:
            cleanup.list_cases(specific_case=specific_case)
            return

        cleanup.run(specific_case=specific_case, auto_confirm=args.yes, notify_email=args.email,
                    force_delete=args.force_delete)
    except KeyboardInterrupt:
        cleanup.logger.info("\n\nInterrupted by user")
        cleanup._print_summary()
        sys.exit(1)
    except Exception as e:
        cleanup.logger.error(f"\nFatal error: {e}")
        import traceback
        cleanup.logger.debug(traceback.format_exc())
        sys.exit(1)


if __name__ == '__main__':
    main()
