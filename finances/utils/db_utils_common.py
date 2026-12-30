"""
Common database utilities used across multiple modules.

This module provides functions that are used by both SQLite and PostgreSQL
specific modules, such as database engine detection and backup type detection.
"""

import re
import sqlite3
import logging
from pathlib import Path
from django.conf import settings

logger = logging.getLogger(__name__)

_COPY_FROM_STDIN_RE = re.compile(r'\bCOPY\b.*\bFROM\s+stdin\s*;', re.IGNORECASE)
_INLINE_META_CMD_RE = re.compile(r'(?:^|;)\s*\\')
_FORBIDDEN_SQL_PATTERNS = (
    re.compile(r'\bCOPY\b.*\bPROGRAM\b', re.IGNORECASE),
    re.compile(r"\bCOPY\b.*\b(?:TO|FROM)\s+'", re.IGNORECASE),
    re.compile(
        r'(?:\b|")(?:lo_import|lo_export|lo_from_bytea|pg_read_file|pg_read_binary_file|'
        r'pg_ls_dir|pg_stat_file|pg_execute_server_program|dblink|dblink_exec)"?\s*\(',
        re.IGNORECASE,
    ),
    re.compile(
        r'\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\b.*\bLANGUAGE\s+(?:c|plpython\w*|plperlu|plsh)\b',
        re.IGNORECASE,
    ),
    re.compile(r'\bCREATE\s+EXTENSION\b', re.IGNORECASE),
    re.compile(r'\bALTER\s+SYSTEM\b', re.IGNORECASE),
    re.compile(r'\bDO\s+\$|\bEXECUTE\b', re.IGNORECASE),
)


def validate_pg_sql_backup(file_path):
    """Validate a plain-text PostgreSQL dump before passing it to psql -f.

    Rejects psql meta-commands (outside COPY ... FROM stdin data blocks) and
    dangerous SQL constructs (single-line or multi-line) such as COPY ... PROGRAM,
    server-side file I/O, CREATE EXTENSION, ALTER SYSTEM, or dynamic EXECUTE.
    Returns (is_valid: bool, error_message: str | None).
    """
    in_copy_stdin = False
    stmt_buf = []
    stmt_start_line = 1
    try:
        with open(file_path, 'r', encoding='utf-8', errors='replace') as handle:
            for line_num, raw_line in enumerate(handle, start=1):
                stripped_nl = raw_line.rstrip('\r\n')
                if in_copy_stdin:
                    if stripped_nl == r'\.':
                        in_copy_stdin = False
                    continue

                lstrip = stripped_nl.lstrip()
                if not lstrip or lstrip.startswith('--'):
                    continue

                if _INLINE_META_CMD_RE.search(stripped_nl):
                    logger.warning("[SQL_VALIDATE] Rejected psql meta-command at line %s", line_num)
                    return False, f"Disallowed psql meta-command at line {line_num}."

                for pattern in _FORBIDDEN_SQL_PATTERNS:
                    if pattern.search(stripped_nl):
                        logger.warning("[SQL_VALIDATE] Rejected forbidden SQL construct at line %s", line_num)
                        return False, f"Disallowed SQL construct at line {line_num}."

                if not stmt_buf:
                    stmt_start_line = line_num
                stmt_buf.append(lstrip)

                if ';' in stripped_nl:
                    combined = ' '.join(stmt_buf)
                    stmt_buf.clear()
                    for pattern in _FORBIDDEN_SQL_PATTERNS:
                        if pattern.search(combined):
                            logger.warning("[SQL_VALIDATE] Rejected forbidden multi-line SQL construct at line %s", stmt_start_line)
                            return False, f"Disallowed SQL construct at line {stmt_start_line}."
                    if _COPY_FROM_STDIN_RE.search(combined):
                        in_copy_stdin = True

            if stmt_buf:
                combined = ' '.join(stmt_buf)
                for pattern in _FORBIDDEN_SQL_PATTERNS:
                    if pattern.search(combined):
                        logger.warning("[SQL_VALIDATE] Rejected forbidden multi-line SQL construct at line %s", stmt_start_line)
                        return False, f"Disallowed SQL construct at line {stmt_start_line}."
    except OSError as exc:
        logger.error("[SQL_VALIDATE] Failed to read SQL backup: %s", exc)
        return False, "Could not read SQL backup file."

    return True, None


def get_database_engine():
    """
    Get the current database engine type.

    Returns:
        str: 'sqlite' or 'postgresql' or 'unknown'
    """
    engine = settings.DATABASES['default']['ENGINE']

    if 'sqlite3' in engine:
        return 'sqlite'
    elif 'postgresql' in engine:
        return 'postgresql'
    else:
        return 'unknown'


def detect_backup_type_by_filename(filename):
    """
    Detect backup type based solely on filename extension.

    This is used when we only have the filename (not a full path),
    such as with Django UploadedFile objects.

    Args:
        filename: str - Just the filename (e.g., "backup.sql")

    Returns:
        str: 'sqlite', 'postgresql', or 'unknown'
    """
    if not filename:
        return 'unknown'

    filename = str(filename).lower()

    if filename.endswith('.sqlite3') or filename.endswith('.db') or filename.endswith('.sqlite'):
        return 'sqlite'
    elif filename.endswith('.json'):
        return 'json'
    elif filename.endswith('.sql'):
        return 'postgresql'
    else:
        return 'unknown'


def detect_backup_type(file_path):
    """
    Detect whether a backup file is SQLite or PostgreSQL.

    Detection strategy:
    1. Check file extension first (.sqlite3, .json, .sql)
    2. Try to open as SQLite database - if successful, it's SQLite
    3. If SQLite fails, check file signature for PostgreSQL dump
    4. PostgreSQL custom format dumps start with 'PGDMP'
    5. Django dumpdata format is valid JSON - check for SweetMoney format

    Args:
        file_path: Path or str to the backup file

    Returns:
        str: 'sqlite', 'postgresql', or 'unknown'
    """
    try:
        file_path = Path(file_path)

        if not file_path.exists():
            logger.error(f"[DETECT_TYPE] File does not exist: {file_path}")
            return 'unknown'

        # STRATEGY 0: Check file extension (fastest)
        suffix = file_path.suffix.lower()
        if suffix == '.sqlite3' or suffix == '.db' or suffix == '.sqlite':
            logger.info(f"[DETECT_TYPE] File extension indicates SQLite: {file_path}")
            # Verify it's actually a valid SQLite file
            try:
                conn = sqlite3.connect(str(file_path))
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' LIMIT 1")
                cursor.fetchone()
                cursor.close()
                conn.close()
                logger.info(f"[DETECT_TYPE] File is SQLite database")
                return 'sqlite'
            except sqlite3.DatabaseError:
                pass
        elif suffix == '.json':
            logger.info(f"[DETECT_TYPE] File extension indicates PostgreSQL (Django dumpdata): {file_path}")
            # Verify it's valid JSON with SweetMoney structure
            try:
                import json
                with open(file_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                # Check if it has SweetMoney backup structure (v3.0 or legacy v2.0)
                if isinstance(data, dict) and (
                    ('format_version' in data and 'data' in data)
                    or ('version' in data and 'objects' in data)
                ):
                    ver = data.get('format_version') or data.get('version')
                    logger.info(f"[DETECT_TYPE] File is SweetMoney JSON backup (version {ver})")
                    return 'json'
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                logger.debug(f"[DETECT_TYPE] Not valid SweetMoney JSON: {e}")
            return 'json'
        elif suffix == '.sql':
            logger.info(f"[DETECT_TYPE] File extension indicates PostgreSQL (pg_dump): {file_path}")
            return 'postgresql'

        # STRATEGY 1: Try to open as SQLite database
        try:
            logger.info(f"[DETECT_TYPE] Attempting to open as SQLite: {file_path}")
            conn = sqlite3.connect(str(file_path))
            cursor = conn.cursor()

            # Try to query sqlite_master (exists in all SQLite databases)
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' LIMIT 1")
            cursor.fetchone()

            cursor.close()
            conn.close()

            logger.info(f"[DETECT_TYPE] File is SQLite database")
            return 'sqlite'

        except sqlite3.DatabaseError as e:
            logger.debug(f"[DETECT_TYPE] Not a SQLite database: {e}")
            # Not SQLite, continue to check PostgreSQL

        # STRATEGY 1.5: Check for JSON content (even without .json extension)
        try:
            import json
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Check if it has SweetMoney backup structure (v3.0 or legacy v2.0)
            if isinstance(data, dict) and (
                ('format_version' in data and 'data' in data)
                or ('version' in data and 'objects' in data)
            ):
                logger.info(f"[DETECT_TYPE] File is SweetMoney JSON backup (no extension, detected by content)")
                return 'json'
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass

        # STRATEGY 2: Check for PostgreSQL custom dump signature
        # PostgreSQL custom format dumps start with "PGDMP" magic bytes
        try:
            with open(file_path, 'rb') as f:
                # Read first 5 bytes
                header = f.read(5)

                # PostgreSQL custom format signature
                if header == b'PGDMP':
                    logger.info(f"[DETECT_TYPE] File is PostgreSQL custom dump (PGDMP signature)")
                    return 'postgresql'

                # Check for plain SQL dump (starts with -- or /*)
                if header.startswith(b'--') or header.startswith(b'/*'):
                    logger.info(f"[DETECT_TYPE] File appears to be PostgreSQL plain SQL dump")
                    return 'postgresql'

        except Exception as e:
            logger.error(f"[DETECT_TYPE] Error reading file header: {e}")

        logger.warning(f"[DETECT_TYPE] Could not determine backup type")
        return 'unknown'

    except Exception as e:
        logger.error(f"[DETECT_TYPE] Error detecting backup type: {e}", exc_info=True)
        return 'unknown'
