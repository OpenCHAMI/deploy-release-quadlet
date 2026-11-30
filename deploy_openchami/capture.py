# SPDX-FileCopyrightText: (C) Copyright 2026 OpenCHAMI a Series of LF Projects, LLC
# SPDX-License-Identifier: MIT

# pylint: disable=consider-using-f-string
"""Capture of deployment files and service logs

At the end of a deployment run (successful or not) copy selected
manifest files and the journal logs of the services that are
dependencies of 'openchami.target' into a directory in the home
directory of the deployment user so they are easy to copy off of the
host.

"""
import sys
from datetime import datetime
from os import (
    chmod,
    chown,
    mkdir,
)
from os.path import (
    dirname,
    exists,
    isfile,
    join as path_join,
    normpath,
    sep as path_separator,
)
from pwd import getpwnam
from shutil import copy2
from subprocess import (
    CalledProcessError,
    run,
)

from .error import (
    ConfigError,
    ContextualError,
)

SERVICE_LOGS_DIR = 'service-logs'
DEPENDENCIES_FILE = '_dependencies.txt'
TARGET_UNIT = 'openchami.target'
NOT_CAPTURED_NOTICE = (
    "This file is not configured to be captured after deployment. To "
    "capture it in future deployments override its file entry in the "
    "configured manifest file list and set 'capture' to true\n"
)


def warn(msg):
    """Produce a warning message on stderr

    """
    sys.stderr.write("WARNING: %s\n" % msg)


class Capturer:
    """Captures manifest files and service logs at the end of a
    deployment run.

    """
    def __init__(self, config):
        """Constructor. 'config' is the deployment tool 'Config'
        object. The time of construction is used as the start of the
        deployment run for the purpose of selecting journal entries,
        so construct the Capturer before running the deployment.

        """
        self.config = config
        self.start_time = datetime.now()
        self.uid = None
        self.gid = None
        self.root = None

    def __setting(self, name, default):
        """Get a setting from the 'capture' section of the
        configuration.

        """
        return self.config.config_by_path(
            "capture.%s" % name, default=default
        )

    def __prepare_root(self):
        """Work out the user and directory that captured files belong
        to.

        """
        username = self.config.config_by_path(
            'manifest.deployment_user.username'
        )
        try:
            user_info = getpwnam(username)
        except KeyError as err:
            raise ContextualError(
                "deployment user '%s' does not exist" % username
            ) from err
        self.uid = user_info.pw_uid
        self.gid = user_info.pw_gid
        directory = self.__setting('directory', 'captured-deployment-files')
        self.root = path_join(user_info.pw_dir, directory)

    def __make_dirs(self, path):
        """Create 'path' and any missing parents below the user's home
        directory, owned by the deployment user and private to it.

        """
        missing = []
        current = path
        while not exists(current):
            missing.append(current)
            current = dirname(current)
        for directory in reversed(missing):
            try:
                mkdir(directory, 0o700)
                chown(directory, self.uid, self.gid)
            except OSError as err:
                raise ContextualError(
                    "unable to create capture directory '%s' - %s" % (
                        directory, err
                    )
                ) from err

    def __capture_destination(self, target):
        """Compute where under the capture root a manifest target
        belongs. Relative targets are located below the deployment
        directory, so they mirror there.

        """
        if target[0] != path_separator:
            target = path_join(
                self.config.config_by_path('manifest.deployment_directory'),
                target
            )
        return path_join(self.root, normpath(target).lstrip(path_separator))

    def __capture_manifest_file(self, file_key, manifest_file):
        """Capture one manifest file, or leave a placeholder if the
        manifest says it may not be captured.

        """
        target = manifest_file['target']
        destination = self.__capture_destination(target)
        self.__make_dirs(dirname(destination))
        try:
            if manifest_file.get('capture', False) is True:
                source = self.__source(target)
                if not isfile(source):
                    # Not generated (yet), for example after an early
                    # failure. Nothing to capture.
                    return
                copy2(source, destination)
            else:
                with open(destination, 'w', encoding='UTF-8') as notice:
                    notice.write(NOT_CAPTURED_NOTICE)
                chmod(destination, 0o644)
            chown(destination, self.uid, self.gid)
        except OSError as err:
            warn(
                "unable to capture manifest file '%s' to '%s' - %s" % (
                    file_key, destination, err
                )
            )

    def __source(self, target):
        """Resolve a manifest target to the absolute path of the
        file on the host.

        """
        if target[0] == path_separator:
            return target
        return path_join(
            self.config.config_by_path('manifest.deployment_directory'),
            target
        )

    def capture_manifest_files(self):
        """Capture the manifest files that are configured to be
        captured and leave a placeholder for each of the others.

        """
        manifest_files = self.config.config_by_path('manifest.files')
        for file_key, manifest_file in manifest_files.items():
            self.__capture_manifest_file(file_key, manifest_file)

    def __service_units(self, logs_dir):
        """List the units that 'openchami.target' depends on, and
        record the dependency tree in the logs directory.

        """
        tree = run(
            ['systemctl', 'list-dependencies', '--all', '--no-pager',
             TARGET_UNIT],
            check=False, capture_output=True, text=True,
        )
        with open(
                path_join(logs_dir, DEPENDENCIES_FILE), 'w', encoding='UTF-8'
        ) as deps_file:
            deps_file.write(tree.stdout)
            deps_file.write(tree.stderr)
        flat = run(
            ['systemctl', 'list-dependencies', '--all', '--plain',
             '--no-legend', '--no-pager', TARGET_UNIT],
            check=False, capture_output=True, text=True,
        )
        units = [TARGET_UNIT]
        for line in flat.stdout.splitlines():
            unit = line.strip().lstrip('●').strip()
            if unit and unit not in units:
                units.append(unit)
        return units

    def __capture_unit_log(self, unit, logs_dir):
        """Write the journal of 'unit' since the start of the
        deployment into the logs directory.

        """
        log_path = path_join(logs_dir, "%s.log" % unit.replace('/', '_'))
        since = self.start_time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(log_path, 'w', encoding='UTF-8') as log_file:
                run(
                    ['journalctl', '-u', unit, '--no-pager',
                     '-o', 'short-iso', '--since', since],
                    check=True, stdout=log_file, stderr=log_file,
                )
            chown(log_path, self.uid, self.gid)
            chmod(log_path, 0o600)
        except (OSError, CalledProcessError) as err:
            warn("unable to capture journal for '%s' - %s" % (unit, err))

    def capture_service_logs(self):
        """Capture the journal logs of 'openchami.target' and all of its
        dependencies.

        """
        logs_dir = path_join(self.root, SERVICE_LOGS_DIR)
        self.__make_dirs(logs_dir)
        try:
            units = self.__service_units(logs_dir)
        except OSError as err:
            raise ContextualError(
                "unable to list dependencies of '%s' - %s" % (
                    TARGET_UNIT, err
                )
            ) from err
        for unit in units:
            self.__capture_unit_log(unit, logs_dir)

    def capture(self):
        """Perform the configured captures. Failures are reported as
        warnings and never raised, so that capturing can not mask the
        result of the deployment run.

        """
        try:
            capture_files = self.__setting('manifest_files', False)
            capture_logs = self.__setting('service_logs', False)
            if not capture_files and not capture_logs:
                return
            self.__prepare_root()
            self.__make_dirs(self.root)
            if capture_files:
                self.capture_manifest_files()
            if capture_logs:
                self.capture_service_logs()
        except (ContextualError, ConfigError, OSError) as err:
            warn("deployment capture failed - %s" % str(err))
