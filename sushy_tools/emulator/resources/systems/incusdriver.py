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
import hashlib
import re
import tempfile
import threading
import uuid

import requests

from sushy_tools.emulator import constants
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

# An instance is rebuilt or erased only if this is "true" in its own
# configuration, a profile does not count.
REBUILD_KEY = 'user.sushy-tools.rebuild'

# What cloud-init reads. The user.* keys are the old names.
CLOUD_INIT_KEYS = ('cloud-init.user-data', 'cloud-init.vendor-data',
                   'cloud-init.network-config', 'user.user-data',
                   'user.vendor-data', 'user.network-config',
                   'user.meta-data')

# To connect and between two reads, in seconds
DOWNLOAD_TIMEOUT = (30, 60)


class IncusDriver(AbstractSystemsDriver):
    """Incus driver

    Power management of Incus instances. A system container has no firmware:
    it only starts from its disk, and there is no boot mode, network boot or
    virtual media. Its operating system is installed by Incus itself, see
    `rebuild`.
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
        # An image is removed after its use, so one rebuild at a time
        self._rebuild_lock = threading.Lock()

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
        """Get the boot device, which is always the disk"""
        self._get(identity)
        return constants.DEVICE_TYPE_HDD

    def set_boot_device(self, identity, boot_source):
        """Accept the disk and nothing else

        A client that wants to boot a ramdisk would otherwise wait for it in
        vain.
        """
        self._get(identity)
        if boot_source != constants.DEVICE_TYPE_HDD:
            raise error.NotSupportedError(
                'An Incus instance cannot boot from %s' % boot_source)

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
        """Get the network interfaces

        The ID is the name of the interface in a container, where the MAC
        address does not help: `systemd-networkd` cannot find a virtual
        Ethernet interface by it. The name in a virtual machine is not known,
        and the ID is the MAC address.
        """
        instance = self._get(identity)
        nics = []
        for name, device in sorted(instance.expanded_devices.items()):
            if device.get('type') != 'nic':
                continue
            mac = (device.get('hwaddr')
                   or instance.expanded_config.get(
                       'volatile.%s.hwaddr' % name))
            if mac:
                interface = None
                if instance.type == 'container':
                    interface = (device.get('name')
                                 or instance.expanded_config.get(
                                     'volatile.%s.name' % name))
                nics.append({'id': interface or mac, 'mac': mac})
        return nics

    def can_rebuild(self, identity):
        """Tell if the instance is marked for rebuilds"""
        return self._get(identity).config.get(REBUILD_KEY) == 'true'

    def _find_rebuildable(self, client, identity, erase):
        instance = self._find(client, identity)
        if instance.config.get(REBUILD_KEY) != 'true':
            raise error.FishyError(
                'Incus instance %s must not be rebuilt: %s is not "true"'
                % (instance.name, REBUILD_KEY), code=403)
        if instance.status != 'Stopped':
            raise error.Conflict(
                'Incus instance %s is not stopped' % instance.name)
        volumes = sorted(
            name for name, device in instance.expanded_devices.items()
            if device.get('type') == 'disk' and device.get('pool')
            and device.get('path') != '/')
        if erase and volumes:
            raise error.Conflict(
                'Incus instance %s has more volumes than its root disk, which '
                'would keep their data: %s'
                % (instance.name, ', '.join(volumes)))
        return instance

    @staticmethod
    def _download(source, target, *hashes):
        url = source['url']
        digest = hashlib.sha256()
        try:
            with requests.get(url, stream=True,
                              timeout=DOWNLOAD_TIMEOUT) as response:
                response.raise_for_status()
                for chunk in response.iter_content(2 ** 20):
                    target.write(chunk)
                    for each in (digest, *hashes):
                        each.update(chunk)
        except requests.RequestException as exc:
            raise error.FishyError('Cannot download %s: %s' % (url, exc))
        if digest.hexdigest() != source['sha256'].lower():
            raise error.FishyError(
                'The SHA-256 checksum of %s is %s instead of %s'
                % (url, digest.hexdigest(), source['sha256']))
        target.seek(0)

    @contextlib.contextmanager
    def _image(self, image, metadata):
        """Have an image in Incus, and remove it later if it was not there"""
        # Incus identifies an image by the checksum of its files, one after
        # the other
        fingerprint = hashlib.sha256()
        with (tempfile.TemporaryFile() as metadata_file,
              tempfile.TemporaryFile() as image_file):
            if metadata:
                self._download(metadata, metadata_file, fingerprint)
            self._download(image, image_file, fingerprint)
            fingerprint = fingerprint.hexdigest()

            with self._connection() as client:
                known = client.images.exists(fingerprint)
                if not known:
                    client.images.create(
                        image_file, metadata=metadata_file if metadata
                        else None)
        try:
            yield fingerprint
        finally:
            if not known:
                try:
                    with self._connection() as client:
                        client.images.get(fingerprint).delete(wait=True)
                except error.FishyError as exc:
                    self._logger.warning('Image %s is left in Incus: %s',
                                         fingerprint, exc)

    def _replace_root(self, identity, source, cloud_init):
        with self._connection() as client:
            name = self._find_rebuildable(
                client, identity, erase=source['type'] == 'none').name
            instance = client.instances.get(name)
            for key in CLOUD_INIT_KEYS:
                instance.config.pop(key, None)
            instance.config.update(cloud_init)
            instance.save(wait=True)
            operation = instance.api.rebuild.post(
                json={'source': source}).json()['operation']
            client.operations.wait_for_operation(operation)

    def rebuild(self, identity, image=None, metadata=None, cloud_init=None):
        """Replace the root disk of the instance

        The name, the UUID, the devices and the limits of the instance stay.
        Its cloud-init configuration is replaced as well: what is not given is
        removed.

        :raises: FishyError with code 403 if the instance is not marked for
                 rebuilds, Conflict if it is running or, without an image, if
                 it has other volumes
        """
        cloud_init = {'cloud-init.%s' % key: value
                      for key, value in (cloud_init or {}).items() if value}
        with self._connection() as client:
            self._find_rebuildable(client, identity, erase=not image)

        def work():
            with self._rebuild_lock:
                if not image:
                    self._replace_root(identity, {'type': 'none'}, {})
                    return
                with self._image(image, metadata) as fingerprint:
                    self._replace_root(
                        identity,
                        {'type': 'image', 'fingerprint': fingerprint},
                        cloud_init)

        return work
