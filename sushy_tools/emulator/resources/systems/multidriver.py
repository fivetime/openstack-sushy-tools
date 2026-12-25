#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from sushy_tools.emulator.resources.systems.base import AbstractSystemsDriver
from sushy_tools import error


def _of_system(name):
    """Pass a call on to the driver that has the system"""
    def method(self, identity, *args, **kwargs):
        return getattr(self._find(identity), name)(identity, *args, **kwargs)

    method.__name__ = name
    return method


def _of_any(name):
    """Pass a call without a system on to the first driver that supports it"""
    def method(self, *args, **kwargs):
        for driver in self._drivers:
            try:
                return getattr(driver, name)(*args, **kwargs)
            except error.NotSupportedError:
                continue
        raise error.NotSupportedError('Not implemented')

    method.__name__ = name
    return method


class MultiDriver(AbstractSystemsDriver):
    """Serve the systems of several drivers"""

    @classmethod
    def initialize(cls, config, logger, drivers):
        cls._config = config
        cls._logger = logger
        cls._drivers = drivers
        return cls

    def _find(self, identity):
        aliases = []
        failure = None
        for driver in self._drivers:
            try:
                driver.uuid(identity)
                return driver
            except error.AliasAccessError as exc:
                aliases.append(exc)
            except error.NotFound:
                continue
            except error.FishyError as exc:
                self._logger.error('Driver %s failed: %s', driver.driver, exc)
                failure = failure or exc

        if len(aliases) > 1:
            raise error.Conflict(
                'Several systems are called %s, use the UUID: %s'
                % (identity, ', '.join(str(alias) for alias in aliases)))
        # The driver that failed may have the system
        if failure:
            raise failure
        if aliases:
            raise aliases[0]
        raise error.NotFound('System %s was not found' % identity)

    @property
    def driver(self):
        """Return human-friendly driver information"""
        return ', '.join(driver.driver for driver in self._drivers)

    @property
    def systems(self):
        """Return the systems of all drivers

        A driver that fails is left out, so that the other systems can still
        be managed.
        """
        systems = []
        failures = []
        for driver in self._drivers:
            try:
                systems.extend(driver.systems)
            except error.FishyError as exc:
                self._logger.error('Driver %s failed: %s', driver.driver, exc)
                failures.append(exc)
        if len(failures) == len(self._drivers):
            raise failures[0]
        return systems

    uuid = _of_system('uuid')
    name = _of_system('name')
    get_power_state = _of_system('get_power_state')
    set_power_state = _of_system('set_power_state')
    get_boot_device = _of_system('get_boot_device')
    set_boot_device = _of_system('set_boot_device')
    get_boot_mode = _of_system('get_boot_mode')
    set_boot_mode = _of_system('set_boot_mode')
    get_secure_boot = _of_system('get_secure_boot')
    set_secure_boot = _of_system('set_secure_boot')
    get_total_memory = _of_system('get_total_memory')
    get_total_cpus = _of_system('get_total_cpus')
    get_bios = _of_system('get_bios')
    get_versions = _of_system('get_versions')
    get_pending_bios = _of_system('get_pending_bios')
    set_bios = _of_system('set_bios')
    apply_pending_bios = _of_system('apply_pending_bios')
    get_pending_versions = _of_system('get_pending_versions')
    set_pending_versions = _of_system('set_pending_versions')
    apply_pending_versions = _of_system('apply_pending_versions')
    set_versions = _of_system('set_versions')
    reset_bios = _of_system('reset_bios')
    reset_versions = _of_system('reset_versions')
    get_nics = _of_system('get_nics')
    get_boot_image = _of_system('get_boot_image')
    set_boot_image = _of_system('set_boot_image')
    get_simple_storage_collection = _of_system('get_simple_storage_collection')
    get_processors = _of_system('get_processors')
    find_or_create_storage_volume = _of_any('find_or_create_storage_volume')
    get_http_boot_uri = _of_system('get_http_boot_uri')
    set_http_boot_uri = _of_any('set_http_boot_uri')
    can_rebuild = _of_system('can_rebuild')
    rebuild = _of_system('rebuild')
