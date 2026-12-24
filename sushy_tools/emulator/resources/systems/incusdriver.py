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

import contextlib
import re
import threading
import uuid

import requests

from sushy_tools.emulator import constants
from sushy_tools.emulator import memoize
from sushy_tools.emulator.resources.systems.base import AbstractSystemsDriver
from sushy_tools import error

try:
    import pylxd
    import pylxd.exceptions

except ImportError:
    pylxd = None


is_loaded = bool(pylxd)

# How long a request waits for a power change, in seconds. A change that fails
# within this time is reported to the client, a slower one goes on in the
# background.
REPLY_TIMEOUT = 5

UNITS = {'': 1, 'B': 1,
         'kB': 10 ** 3, 'MB': 10 ** 6, 'GB': 10 ** 9, 'TB': 10 ** 12,
         'KiB': 2 ** 10, 'MiB': 2 ** 20, 'GiB': 2 ** 30, 'TiB': 2 ** 40}


class IncusDriver(AbstractSystemsDriver):
    """Incus driver

    Power management of Incus instances. A system container has no firmware:
    its boot device is only remembered, and there is no boot mode, network
    boot or virtual media.
    """

    # What a Redfish reset does: Incus action, by force, on a running instance
    POWER_ACTIONS = {
        'On': ('start', False, False),
        'ForceOn': ('start', False, False),
        'ForceOff': ('stop', True, True),
        'GracefulShutdown': ('stop', False, True),
        'ForceRestart': ('restart', True, True),
        'GracefulRestart': ('restart', False, True),
    }

    @classmethod
    def initialize(cls, config, logger, socket):
        cls._config = config
        cls._logger = logger
        cls._socket = socket
        return cls

    def __init__(self):
        super().__init__()
        self._client = None
        self._boot_devices = memoize.PersistentDict()
        if hasattr(self._boot_devices, 'make_permanent'):
            self._boot_devices.make_permanent(
                self._config.get('SUSHY_EMULATOR_STATE_DIR'), 'incusdriver')

    @contextlib.contextmanager
    def _connection(self):
        try:
            # Connecting costs more than a lookup, and a request needs several
            if self._client is None:
                self._client = pylxd.Client(endpoint=self._socket)
            yield self._client

        except pylxd.exceptions.NotFound as exc:
            raise error.NotFound('Incus: %s' % exc)

        except (pylxd.exceptions.ClientConnectionFailed,
                pylxd.exceptions.LXDAPIException,
                requests.RequestException) as exc:
            self._client = None
            raise error.FishyError(
                'Error from Incus at %s: %s' % (self._socket, exc))

    @staticmethod
    def _uuid(instance):
        return instance.expanded_config.get('volatile.uuid')

    def _find(self, client, identity):
        try:
            wanted = str(uuid.UUID(identity))
        except ValueError:
            wanted = None

        for instance in client.instances.all(recursion=1):
            if wanted and self._uuid(instance) == wanted:
                return instance
            if instance.name == identity:
                raise error.AliasAccessError(self._uuid(instance))

        raise error.NotFound('Incus instance %s was not found' % identity)

    def _get(self, identity):
        with self._connection() as client:
            return self._find(client, identity)

    @property
    def driver(self):
        """Return human-friendly driver information"""
        return '<incus>'

    @property
    def systems(self):
        """Return the UUIDs of all instances"""
        with self._connection() as client:
            return [self._uuid(instance)
                    for instance in client.instances.all(recursion=1)]

    def uuid(self, identity):
        """Get the instance UUID"""
        return self._uuid(self._get(identity))

    def name(self, identity):
        """Get the instance name"""
        return self._get(identity).name

    def get_power_state(self, identity):
        """Get the power state

        :returns: *On*, *Off* or `None` if Incus cannot tell
        """
        status = self._get(identity).status
        if status == 'Error':
            return None
        return 'Off' if status == 'Stopped' else 'On'

    def set_power_state(self, identity, state):
        """Set the power state

        :param state: *On*, *ForceOn*, *ForceOff*, *GracefulShutdown*,
            *GracefulRestart* or *ForceRestart*. As with libvirt, all but the
            first two do nothing to an instance that is not running.
        :raises: FishyError if the change fails right away. The failure of a
            change that takes longer is logged.
        """
        try:
            action, force, on_running = self.POWER_ACTIONS[state]
        except KeyError:
            raise error.NotSupportedError(
                'Power state %s is not supported by Incus' % state)

        with self._connection() as client:
            instance = self._find(client, identity)
            if (instance.status != 'Stopped') != on_running:
                return

            # An instance that does not shut down in time is left running
            timeout = self._config.get(
                'SUSHY_EMULATOR_INCUS_SHUTDOWN_TIMEOUT', 300)
            operation = instance.api.state.put(json={
                'action': action, 'force': force, 'timeout': timeout,
            }).json()['operation']

        failures = []
        lock = threading.Lock()
        replied = False

        def wait():
            try:
                with self._connection() as client:
                    client.operations.wait_for_operation(operation)
            except error.FishyError as exc:
                with lock:
                    failures.append(exc)
                    if replied:
                        self._logger.error(
                            'Incus instance %s: %s failed: %s',
                            instance.name, state, exc)

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        waiter.join(REPLY_TIMEOUT)
        with lock:
            replied = True
            if failures:
                raise failures[0]

    def get_boot_device(self, identity):
        """Get the boot device that was last set"""
        return self._boot_devices.get(self.uuid(identity),
                                      constants.DEVICE_TYPE_HDD)

    def set_boot_device(self, identity, boot_source):
        """Remember the boot device, which has no effect on a container"""
        self._boot_devices[self.uuid(identity)] = boot_source

    def get_total_memory(self, identity):
        """Get the memory limit in GiB"""
        limit = self._get(identity).expanded_config.get('limits.memory', '')
        match = re.fullmatch(r'(\d+)\s*([a-zA-Z]*)', limit)
        if not match or match.group(2) not in UNITS:
            raise error.NotSupportedError('No fixed memory limit')
        return int(match.group(1)) * UNITS[match.group(2)] // 2 ** 30

    def get_total_cpus(self, identity):
        """Get the number of CPUs from the CPU limit"""
        limit = self._get(identity).expanded_config.get('limits.cpu')
        if not limit:
            raise error.NotSupportedError('No CPU limit')
        if limit.isdigit():
            return int(limit)
        # A set of CPUs, such as 0-3,8
        ranges = [part.split('-') for part in limit.split(',')]
        return sum(int(cpus[-1]) - int(cpus[0]) + 1 for cpus in ranges)

    def get_processors(self, identity):
        """Get one processor for each CPU of the CPU limit"""
        return [{'id': 'CPU%d' % cpu, 'socket': 'CPU %d' % cpu,
                 'model': 'N/A', 'vendor': 'N/A', 'cores': '1', 'threads': '1'}
                for cpu in range(self.get_total_cpus(identity))]

    def get_nics(self, identity):
        """Get the network interfaces"""
        instance = self._get(identity)
        macs = []
        for name, device in sorted(instance.expanded_devices.items()):
            if device.get('type') != 'nic':
                continue
            mac = (device.get('hwaddr')
                   or instance.expanded_config.get(
                       'volatile.%s.hwaddr' % name))
            if mac:
                macs.append(mac)
        return [{'id': mac, 'mac': mac} for mac in macs]
