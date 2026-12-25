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

import hashlib
import threading
from unittest import mock

from oslotest import base
import requests

from sushy_tools.emulator.resources.systems import incusdriver
from sushy_tools import error

UUID = 'c7a5fdbd-cdaf-9455-926a-d65c16db1809'


class FakeAPIError(Exception):
    pass


class FakeNotFound(FakeAPIError):
    pass


class FakeConnectionFailed(Exception):
    pass


class FakeInstance:
    def __init__(self, name, uuid, status='Running', config=None,
                 devices=None):
        self.name = name
        self.status = status
        self.type = 'container'
        self.config = {'volatile.uuid': uuid, **(config or {})}
        self.expanded_config = self.config
        self.expanded_devices = devices or {}
        self.api = mock.MagicMock()
        self.api.state.put.return_value.json.return_value = {
            'operation': '/1.0/operations/op1'}
        self.api.rebuild.post.return_value.json.return_value = {
            'operation': '/1.0/operations/op2'}
        self.save = mock.MagicMock()


class IncusBaseTestCase(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        pylxd = mock.MagicMock()
        pylxd.exceptions.LXDAPIException = FakeAPIError
        pylxd.exceptions.NotFound = FakeNotFound
        pylxd.exceptions.ClientConnectionFailed = FakeConnectionFailed
        patcher = mock.patch.object(incusdriver, 'pylxd', pylxd)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pylxd = pylxd
        self.client = pylxd.Client.return_value

        self.node = FakeInstance(
            'node1', UUID,
            config={'limits.memory': '64GiB', 'limits.cpu': '32',
                    'volatile.eth0.hwaddr': '00:16:3e:00:00:01'},
            devices={'root': {'type': 'disk'},
                     'eth1': {'type': 'nic', 'hwaddr': '00:16:3e:00:00:02'},
                     'eth0': {'type': 'nic'}})
        self.client.instances.all.return_value = [
            FakeInstance('other', '11111111-1111-1111-1111-111111111111'),
            self.node]

        self.logger = mock.MagicMock()
        self.driver = incusdriver.IncusDriver.initialize(
            {}, self.logger, '/run/incus.sock')()


class IncusDriverTestCase(IncusBaseTestCase):

    def _state_calls(self):
        return [c.kwargs['json'] for c in
                self.node.api.state.put.call_args_list]

    def test_systems(self):
        self.assertEqual(
            ['11111111-1111-1111-1111-111111111111', UUID],
            self.driver.systems)
        self.pylxd.Client.assert_called_once_with(
            endpoint='/run/incus.sock')

    def test_identity(self):
        self.assertEqual(UUID, self.driver.uuid(UUID))
        self.assertEqual(UUID, self.driver.uuid(UUID.upper()))
        self.assertEqual('node1', self.driver.name(UUID))

    def test_name_is_an_alias(self):
        exc = self.assertRaises(
            error.AliasAccessError, self.driver.uuid, 'node1')
        self.assertEqual(UUID, str(exc))

    def test_not_found(self):
        self.assertRaises(error.NotFound, self.driver.uuid, 'nope')
        self.assertRaises(error.NotFound, self.driver.uuid,
                          '22222222-2222-2222-2222-222222222222')

    def test_server_down(self):
        self.pylxd.Client.side_effect = FakeConnectionFailed('refused')
        exc = self.assertRaises(error.FishyError, self.driver.uuid, UUID)
        self.assertNotIsInstance(exc, error.NotFound)
        self.assertIn('refused', str(exc))

    def test_connection_is_kept_until_it_fails(self):
        self.driver.uuid(UUID)
        self.driver.name(UUID)
        self.assertEqual(1, self.pylxd.Client.call_count)

        self.client.instances.all.side_effect = [
            requests.ConnectionError('restarting'), [self.node]]
        self.assertRaises(error.FishyError, self.driver.uuid, UUID)
        self.assertEqual(UUID, self.driver.uuid(UUID))
        self.assertEqual(2, self.pylxd.Client.call_count)

    def test_power_state(self):
        for status, expected in (('Running', 'On'), ('Frozen', 'On'),
                                 ('Stopped', 'Off'), ('Error', None)):
            self.node.status = status
            self.assertEqual(expected, self.driver.get_power_state(UUID))

    def test_power_on(self):
        self.node.status = 'Stopped'
        for state in ('On', 'ForceOn'):
            self.driver.set_power_state(UUID, state)
        self.assertEqual(['start', 'start'],
                         [c['action'] for c in self._state_calls()])

    def test_power_off(self):
        self.driver.set_power_state(UUID, 'ForceOff')
        self.driver.set_power_state(UUID, 'GracefulShutdown')
        forced, graceful = self._state_calls()
        self.assertEqual(('stop', True), (forced['action'], forced['force']))
        self.assertEqual({'action': 'stop', 'force': False, 'timeout': 300},
                         graceful)

    def test_restart(self):
        self.driver.set_power_state(UUID, 'ForceRestart')
        self.driver.set_power_state(UUID, 'GracefulRestart')
        self.assertEqual(
            [('restart', True), ('restart', False)],
            [(c['action'], c['force']) for c in self._state_calls()])

    def test_nothing_to_do(self):
        self.driver.set_power_state(UUID, 'On')
        self.node.status = 'Stopped'
        for state in ('ForceOff', 'GracefulShutdown', 'ForceRestart',
                      'GracefulRestart'):
            self.driver.set_power_state(UUID, state)
        self.node.api.state.put.assert_not_called()

    def test_unsupported_power_state(self):
        self.assertRaises(error.NotSupportedError,
                          self.driver.set_power_state, UUID, 'Nmi')

    def test_shutdown_timeout_is_configurable(self):
        self.driver._config['SUSHY_EMULATOR_INCUS_SHUTDOWN_TIMEOUT'] = 60
        self.driver.set_power_state(UUID, 'GracefulShutdown')
        self.assertEqual(60, self._state_calls()[0]['timeout'])

    def test_power_failure_is_reported(self):
        self.node.status = 'Stopped'
        self.client.operations.wait_for_operation.side_effect = (
            FakeAPIError('no space left'))
        exc = self.assertRaises(error.FishyError, self.driver.set_power_state,
                                UUID, 'On')
        self.assertIn('no space left', str(exc))

    def test_slow_change_goes_on_in_the_background(self):
        release, logged = threading.Event(), threading.Event()

        def wait(operation):
            release.wait(10)
            raise FakeAPIError('shutdown timed out')

        self.client.operations.wait_for_operation.side_effect = wait
        self.logger.error.side_effect = lambda *args: logged.set()
        with mock.patch.object(incusdriver, 'REPLY_TIMEOUT', 0.01):
            self.driver.set_power_state(UUID, 'GracefulShutdown')
        self.logger.error.assert_not_called()
        release.set()
        self.assertTrue(logged.wait(10))

    def test_boot_device(self):
        self.assertEqual('Hdd', self.driver.get_boot_device(UUID))
        self.driver.set_boot_device(UUID, 'Hdd')
        for device in ('Pxe', 'Cd'):
            self.assertRaises(error.NotSupportedError,
                              self.driver.set_boot_device, UUID, device)
        self.assertEqual('Hdd', self.driver.get_boot_device(UUID))
        self.assertRaises(error.NotFound, self.driver.set_boot_device,
                          'nope', 'Hdd')

    def test_no_firmware_nor_media(self):
        self.assertRaises(error.NotSupportedError,
                          self.driver.get_boot_mode, UUID)
        self.assertRaises(error.NotSupportedError,
                          self.driver.set_boot_image, UUID, 'Cd', '/x.iso')

    def test_memory(self):
        for limit, expected in (('64GiB', 64), ('65536MiB', 64),
                                ('68719476736', 64), ('64GB', 59)):
            self.node.expanded_config['limits.memory'] = limit
            self.assertEqual(expected, self.driver.get_total_memory(UUID))
        for limit in ('50%', ''):
            self.node.expanded_config['limits.memory'] = limit
            self.assertRaises(error.NotSupportedError,
                              self.driver.get_total_memory, UUID)

    def test_cpus(self):
        for limit, expected in (('32', 32), ('0-3', 4), ('0-3,8', 5),
                                ('5,7', 2)):
            self.node.expanded_config['limits.cpu'] = limit
            self.assertEqual(expected, self.driver.get_total_cpus(UUID))
        del self.node.expanded_config['limits.cpu']
        self.assertRaises(error.NotSupportedError,
                          self.driver.get_total_cpus, UUID)

    def test_processors(self):
        self.node.expanded_config['limits.cpu'] = '0-1'
        self.assertEqual(
            [{'id': 'CPU0', 'socket': 'CPU 0', 'model': 'N/A',
              'vendor': 'N/A', 'cores': '1', 'threads': '1'},
             {'id': 'CPU1', 'socket': 'CPU 1', 'model': 'N/A',
              'vendor': 'N/A', 'cores': '1', 'threads': '1'}],
            self.driver.get_processors(UUID))
        del self.node.expanded_config['limits.cpu']
        self.assertRaises(error.NotSupportedError,
                          self.driver.get_processors, UUID)

    def test_nics(self):
        self.assertEqual(
            [{'id': '00:16:3e:00:00:01', 'mac': '00:16:3e:00:00:01'},
             {'id': '00:16:3e:00:00:02', 'mac': '00:16:3e:00:00:02'}],
            self.driver.get_nics(UUID))

    def test_nics_of_a_container_have_names(self):
        self.node.expanded_devices['eth1']['name'] = 'lan'
        self.node.expanded_config['volatile.eth0.name'] = 'eth0'
        self.assertEqual(
            [{'id': 'eth0', 'mac': '00:16:3e:00:00:01'},
             {'id': 'lan', 'mac': '00:16:3e:00:00:02'}],
            self.driver.get_nics(UUID))
        self.node.type = 'virtual-machine'
        self.assertEqual('00:16:3e:00:00:02',
                         self.driver.get_nics(UUID)[1]['id'])


class IncusRebuildTestCase(IncusBaseTestCase):

    def setUp(self):
        super().setUp()
        self.node.status = 'Stopped'
        self.node.config = {
            'user.sushy-tools.rebuild': 'true', 'limits.cpu': '2',
            'cloud-init.vendor-data': 'old', 'user.user-data': 'old'}
        self.client.instances.get.return_value = self.node

        self.files = {'http://img/root': b'root', 'http://img/meta': b'meta'}
        patcher = mock.patch.object(requests, 'get', self._get)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.images.exists.return_value = False
        self.uploads = []
        self.client.images.create.side_effect = (
            lambda image, metadata: self.uploads.append(
                (image.read(), metadata and metadata.read())))

    def _get(self, url, **kwargs):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        if url in self.files:
            response.iter_content.return_value = [
                self.files[url][:2], self.files[url][2:]]
        else:
            response.raise_for_status.side_effect = requests.HTTPError('404')
        return response

    @staticmethod
    def _source(name, content):
        return {'url': 'http://img/%s' % name,
                'sha256': hashlib.sha256(content).hexdigest()}

    def test_can_rebuild(self):
        self.assertTrue(self.driver.can_rebuild(UUID))
        self.node.config = {'user.sushy-tools.rebuild': 'false'}
        self.assertFalse(self.driver.can_rebuild(UUID))

    def test_mark_from_profile_does_not_count(self):
        self.node.expanded_config = {'volatile.uuid': UUID, **self.node.config}
        self.node.config = {}
        self.assertFalse(self.driver.can_rebuild(UUID))
        exc = self.assertRaises(
            error.FishyError, self.driver.rebuild, UUID)
        self.assertEqual(403, exc.code)

    def test_rebuild(self):
        self.driver.rebuild(
            UUID, image=self._source('root', b'root'),
            cloud_init={'user-data': '#cloud-config', 'network-config': ''})()

        fingerprint = hashlib.sha256(b'root').hexdigest()
        self.assertEqual([(b'root', None)], self.uploads)
        self.assertEqual(
            {'user.sushy-tools.rebuild': 'true', 'limits.cpu': '2',
             'cloud-init.user-data': '#cloud-config'}, self.node.config)
        self.node.save.assert_called_once_with(wait=True)
        self.node.api.rebuild.post.assert_called_once_with(
            json={'source': {'type': 'image', 'fingerprint': fingerprint}})
        self.client.operations.wait_for_operation.assert_called_once_with(
            '/1.0/operations/op2')
        self.client.images.get.assert_called_once_with(fingerprint)
        self.client.images.get.return_value.delete.assert_called_once_with(
            wait=True)

    def test_rebuild_from_split_image(self):
        self.driver.rebuild(
            UUID, image=self._source('root', b'root'),
            metadata=self._source('meta', b'meta'))()
        self.assertEqual([(b'root', b'meta')], self.uploads)
        self.node.api.rebuild.post.assert_called_once_with(
            json={'source': {
                'type': 'image',
                'fingerprint': hashlib.sha256(b'metaroot').hexdigest()}})

    def test_rebuild_from_known_image(self):
        self.client.images.exists.return_value = True
        self.driver.rebuild(UUID, image=self._source('root', b'root'))()
        self.assertEqual([], self.uploads)
        self.node.api.rebuild.post.assert_called_once()
        self.client.images.get.assert_not_called()

    def test_bad_checksum_or_download_changes_nothing(self):
        for source in (self._source('root', b'other'),
                       self._source('missing', b'root')):
            work = self.driver.rebuild(UUID, image=source)
            self.assertRaises(error.FishyError, work)
        self.assertEqual([], self.uploads)
        self.node.save.assert_not_called()
        self.node.api.rebuild.post.assert_not_called()

    def test_failed_rebuild_removes_image(self):
        self.client.operations.wait_for_operation.side_effect = (
            FakeAPIError('disk full'))
        work = self.driver.rebuild(UUID, image=self._source('root', b'root'))
        exc = self.assertRaises(error.FishyError, work)
        self.assertIn('disk full', str(exc))
        self.client.images.get.return_value.delete.assert_called_once()

    def test_erase(self):
        self.driver.rebuild(UUID)()
        self.assertEqual([], self.uploads)
        self.assertEqual(
            {'user.sushy-tools.rebuild': 'true', 'limits.cpu': '2'},
            self.node.config)
        self.node.api.rebuild.post.assert_called_once_with(
            json={'source': {'type': 'none'}})

    def test_erase_refuses_other_volumes(self):
        self.node.expanded_devices = {
            'root': {'type': 'disk', 'pool': 'p', 'path': '/'},
            'modules': {'type': 'disk', 'source': '/lib/modules',
                        'path': '/lib/modules'}}
        self.driver.rebuild(UUID)
        self.node.expanded_devices['data'] = {
            'type': 'disk', 'pool': 'p', 'source': 'vol', 'path': '/data'}
        exc = self.assertRaises(error.Conflict, self.driver.rebuild, UUID)
        self.assertIn('data', str(exc))
        self.driver.rebuild(UUID, image=self._source('root', b'root'))

    def test_running(self):
        self.node.status = 'Running'
        self.assertRaises(error.Conflict, self.driver.rebuild, UUID)

    def test_checked_again_in_the_background(self):
        work = self.driver.rebuild(UUID)
        self.node.config = {}
        self.assertRaises(error.FishyError, work)
        self.node.api.rebuild.post.assert_not_called()
